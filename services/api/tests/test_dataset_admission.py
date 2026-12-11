from __future__ import annotations

import builtins
import copy
import hashlib
import json
import math
import os
import re
import sys
import time
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path, PurePosixPath

import pytest
from pydantic import ValidationError

from ge_api.services import dataset_admission as admission_module
from ge_api.services import fs_clock
from ge_api.services.dataset_admission import (
    AdmissionFinding,
    AdmissionReceipt,
    AdmissionReportCorrupt,
    AllowedNopExceptionPolicy,
    OracleCalibrationPolicy,
    admission_report_from_document,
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


def _open_parquet_fixture(path: Path):
    root_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        opened = admission_module._open_regular_at(root_fd, PurePosixPath(path.name))
    finally:
        os.close(root_fd)
    assert opened is not None
    return opened


def _task_tree_digest(files: dict[str, bytes]) -> str:
    inventory = [
        {"digest": _digest(files[path]), "path": path} for path in sorted(files)
    ]
    return _digest(_canonical_bytes(inventory))


def _typed_source_value(value: object) -> object:
    if value is None:
        return ["null"]
    if isinstance(value, bool):
        return ["boolean", value]
    if isinstance(value, int):
        return ["integer", str(value)]
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("non-finite source value")
        return ["float", value.hex()]
    if isinstance(value, str):
        return ["string", value]
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("non-finite source value")
        return ["decimal", str(value)]
    if isinstance(value, datetime):
        return ["datetime", value.isoformat()]
    if isinstance(value, date):
        return ["date", value.isoformat()]
    if isinstance(value, bytes):
        return ["binary", value.hex()]
    if isinstance(value, (list, tuple)):
        return ["array", [_typed_source_value(item) for item in value]]
    if isinstance(value, dict) and all(isinstance(key, str) for key in value):
        return [
            "object",
            [[key, _typed_source_value(value[key])] for key in sorted(value)],
        ]
    raise TypeError("unsupported source value")


def _canonical_source_bytes(value: object) -> bytes:
    return _canonical_bytes(_typed_source_value(value))


def _source_member_identity(row: dict[str, object], *identity_fields: str) -> str:
    identity = {
        "fields": [[field, row[field]] for field in identity_fields],
    }
    return _digest(_canonical_source_bytes(identity))


def _source_jsonl_row(task_id: str = "incident-1") -> dict[str, object]:
    return {
        "category": "service-management",
        "prompt": "Resolve the assigned incident.",
        "source_publication_date": "2025-04-01",
        "task_id": task_id,
    }


def _harbor_task(task_id: str = "incident-1") -> dict[str, object]:
    return {
        "environment_subtype": "browser",
        "instruction": "Resolve the assigned incident.",
        "name": f"enterpriseops/{task_id}",
        "source_task_id": task_id,
    }


def _task_toml(task_id: str = "incident-1", *, mode: str = "separate") -> bytes:
    return f'name = "{task_id}"\n\n[verifier]\nenvironment_mode = "{mode}"\n'.encode()


def _conversion_index_row(task_id: str = "incident-1") -> dict[str, object]:
    task = _harbor_task(task_id)
    source_row = _source_jsonl_row(task_id)
    instruction = str(task["instruction"]).encode("utf-8")
    return {
        "grader_only": [],
        "harbor_name": task["name"],
        "instruction_digest": _digest(instruction),
        "source_artifact": "enterpriseops/source/tasks.jsonl",
        "source_identity": _source_member_identity(source_row, "task_id"),
        "source_task_id": task["source_task_id"],
        "source_values_digest": _digest(_canonical_source_bytes(source_row)),
        "task_files": [],
        "task_tree_digest": _task_tree_digest(
            {
                "instruction.md": instruction,
                "task.toml": _task_toml(task_id),
                "tests/test.sh": b"#!/bin/sh\nexit 0\n",
            }
        ),
    }


def _nop_summary() -> dict[str, object]:
    return {
        "kind": "nop",
        "status": "passed",
        "task_ids": ["enterpriseops/incident-1"],
    }


def _oracle_summary() -> dict[str, object]:
    return {
        "kind": "oracle",
        "status": "passed",
        "task_ids": ["enterpriseops/incident-1"],
    }


def _real_agent_summaries() -> list[dict[str, object]]:
    return [
        {
            "agent": agent,
            "environment_subtype": "browser",
            "kind": "real_agent",
            "task_id": "enterpriseops/incident-1",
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
                    "identity_fields": ["task_id"],
                    "member_mode": "rows",
                    "media_type": "application/x-ndjson",
                    "path": "enterpriseops/source/tasks.jsonl",
                    "size_bytes": len(source_bytes),
                    "tabular": {
                        "columns": [
                            "category",
                            "prompt",
                            "source_publication_date",
                            "task_id",
                        ],
                        "row_count": 1,
                    },
                }
            ]
        },
        "conversion_contract": {
            "fields": [
                {"disposition": "metadata", "source": "category"},
                {"disposition": "instruction", "source": "prompt"},
                {
                    "disposition": "metadata",
                    "source": "source_publication_date",
                },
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
            "task_identity_digest": _task_identity_digest("enterpriseops/incident-1"),
            "task_index_digest": "sha256:" + "e" * 64,
            "verifier_modes": ["separate"],
        },
        "product_metadata": {
            "category": {
                "evidence_digest": _digest(source_bytes),
                "evidence_path": "enterpriseops/source/tasks.jsonl",
                "kind": "value",
                "match": "utf8_exact",
                "value": "service-management",
            },
            "domain": {
                "kind": "waiver",
                "reason": "The upstream benchmark does not define a domain.",
            },
            "source_publication_date": {
                "evidence_digest": _digest(source_bytes),
                "evidence_path": "enterpriseops/source/tasks.jsonl",
                "kind": "value",
                "match": "utf8_exact",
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


def _waive_evidenced_product_metadata(receipt: dict[str, object]) -> None:
    metadata = receipt["product_metadata"]
    assert isinstance(metadata, dict)
    for field in ("category", "source_publication_date"):
        metadata[field] = {
            "kind": "waiver",
            "reason": (
                "This source-validation fixture does not exercise product metadata."
            ),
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


def _conversion_mapping_digest(*rows: dict[str, object]) -> str:
    return admission_module._conversion_mapping_digest(
        [
            admission_module._ConversionIndexRow.model_validate_json(
                _canonical_bytes(row)
            )
            for row in rows
        ]
    )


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
    (task_root / "task.toml").write_bytes(_task_toml())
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
    output["task_identity_digest"] = _task_identity_digest("enterpriseops/incident-1")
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


def _add_task_from_existing_source(
    catalog_root: Path,
    definition: DatasetPipelineDefinition,
    receipt: dict[str, object],
    task_id: str,
) -> DatasetPipelineDefinition:
    dataset_root = catalog_root / "enterpriseops"
    task_root = dataset_root / "tasks" / task_id
    (task_root / "tests").mkdir(parents=True)
    (task_root / "instruction.md").write_text(
        str(_harbor_task(task_id)["instruction"]), encoding="utf-8"
    )
    (task_root / "task.toml").write_bytes(_task_toml(task_id))
    (task_root / "tests" / "test.sh").write_text(
        "#!/bin/sh\nexit 0\n", encoding="utf-8"
    )
    task_ids = ("incident-1", task_id)
    manifest_bytes = _manifest_bytes(*task_ids)
    second_task = _harbor_task(task_id)
    second_task["source_task_id"] = "incident-1"
    task_index_bytes = _canonical_bytes([_harbor_task(), second_task])
    (dataset_root / "tasks" / "dataset.toml").write_bytes(manifest_bytes)
    (dataset_root / "task-index.json").write_bytes(task_index_bytes)
    output = receipt["output_inventory"]
    assert isinstance(output, dict)
    output.update(
        {
            "manifest_digest": _digest(manifest_bytes),
            "task_count": 2,
            "task_identity_digest": _task_identity_digest(
                *(f"enterpriseops/{item}" for item in task_ids)
            ),
            "task_index_digest": _digest(task_index_bytes),
        }
    )
    conversion = receipt["conversion_index"]
    assert isinstance(conversion, dict)
    conversion["task_identity_count"] = 2
    identity = receipt["identity"]
    assert isinstance(identity, dict)
    identity["expected_task_count"] = 2
    first_row = _conversion_index_row()
    second_row = _conversion_index_row(task_id)
    for field in ("source_identity", "source_task_id", "source_values_digest"):
        second_row[field] = first_row[field]
    definition = definition.model_copy(update={"task_count": 2})
    return _rewrite_conversion_index(
        catalog_root, definition, receipt, [first_row, second_row]
    )


def _replace_source_with_parquet(
    catalog_root: Path,
    receipt: dict[str, object],
    rows: list[dict[str, object]],
) -> bytes:
    import duckdb

    source_path = catalog_root / "enterpriseops" / "source" / "tasks.parquet"
    connection = duckdb.connect(":memory:")
    try:
        connection.execute(
            "CREATE TABLE source_rows ("
            "category VARCHAR, prompt VARCHAR, source_publication_date VARCHAR, "
            "task_id VARCHAR)"
        )
        connection.executemany(
            "INSERT INTO source_rows VALUES (?, ?, ?, ?)",
            [
                (
                    row["category"],
                    row["prompt"],
                    row["source_publication_date"],
                    row["task_id"],
                )
                for row in rows
            ],
        )
        connection.execute(
            "COPY source_rows TO ? (FORMAT PARQUET)",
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
                "columns": [
                    "category",
                    "prompt",
                    "source_publication_date",
                    "task_id",
                ],
                "row_count": len(rows),
            },
        }
    )
    return source_bytes


def _rewrite_task_toml(
    catalog_root: Path,
    definition: DatasetPipelineDefinition,
    receipt: dict[str, object],
    task_toml: bytes,
) -> DatasetPipelineDefinition:
    task_root = catalog_root / "enterpriseops" / "tasks" / "incident-1"
    (task_root / "task.toml").write_bytes(task_toml)
    row = _conversion_index_row()
    row["task_tree_digest"] = _task_tree_digest(
        {
            "instruction.md": (task_root / "instruction.md").read_bytes(),
            "task.toml": task_toml,
            "tests/test.sh": (task_root / "tests" / "test.sh").read_bytes(),
        }
    )
    return _rewrite_conversion_index(catalog_root, definition, receipt, [row])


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
    assert receipt.source_inventory.artifacts[0].identity_fields == ("task_id",)
    with pytest.raises(ValidationError, match="extra_forbidden"):
        _validate(extra)


def test_receipt_accepts_closed_opaque_source_member_mode() -> None:
    receipt = _receipt()
    source_inventory = receipt["source_inventory"]
    assert isinstance(source_inventory, dict)
    artifacts = source_inventory["artifacts"]
    assert isinstance(artifacts, list)
    artifacts[0] = {
        "digest": "sha256:" + "1" * 64,
        "member_mode": "opaque",
        "media_type": "application/octet-stream",
        "path": "enterpriseops/source/payload.bin",
        "size_bytes": 7,
    }

    parsed = _validate(receipt)

    assert parsed.source_inventory.artifacts[0].member_mode == "opaque"


@pytest.mark.parametrize(
    "mode,field,value,expected_error_field",
    [
        (None, "identity_fields", ["task_id"], "member_mode"),
        ("rows", "identity_fields", None, "identity_fields"),
        ("opaque", "identity_fields", ["task_id"], "identity_fields"),
        (
            "opaque",
            "tabular",
            {"columns": ["task_id"], "row_count": 1},
            "tabular",
        ),
        ("unknown", "identity_fields", ["task_id"], "member_mode"),
    ],
)
def test_receipt_rejects_malformed_or_ambiguous_source_member_modes(
    mode: str | None,
    field: str,
    value: object,
    expected_error_field: str,
) -> None:
    receipt = _receipt()
    source_inventory = receipt["source_inventory"]
    assert isinstance(source_inventory, dict)
    artifacts = source_inventory["artifacts"]
    assert isinstance(artifacts, list)
    artifact = artifacts[0]
    assert isinstance(artifact, dict)
    if mode is None:
        artifact.pop("member_mode")
    else:
        artifact["member_mode"] = mode
    if value is None:
        artifact.pop(field)
    else:
        artifact[field] = value

    with pytest.raises(ValidationError) as raised:
        _validate(receipt)

    errors = raised.value.errors()
    if expected_error_field == "member_mode":
        assert any(
            error["type"] in {"union_tag_invalid", "union_tag_not_found"}
            for error in errors
        )
    else:
        assert any(error["loc"][-1] == expected_error_field for error in errors)


@pytest.mark.parametrize("duplicate", ["identity_fields", "contract_source"])
def test_receipt_rejects_ambiguous_source_field_declarations(
    duplicate: str,
) -> None:
    receipt = _receipt()
    if duplicate == "identity_fields":
        source_inventory = receipt["source_inventory"]
        assert isinstance(source_inventory, dict)
        artifacts = source_inventory["artifacts"]
        assert isinstance(artifacts, list)
        artifact = artifacts[0]
        assert isinstance(artifact, dict)
        artifact["identity_fields"] = ["task_id", "task_id"]
    else:
        contract = receipt["conversion_contract"]
        assert isinstance(contract, dict)
        fields = contract["fields"]
        assert isinstance(fields, list)
        fields.append(copy.deepcopy(fields[0]))

    with pytest.raises(ValidationError):
        _validate(receipt)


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


@pytest.mark.parametrize(
    "path",
    [
        ("product_metadata", "title"),
        ("product_metadata", "summary"),
        ("product_metadata", "domain", "reason"),
        ("conversion_contract", "generator_id"),
    ],
)
def test_receipt_rejects_whitespace_only_required_strings(
    path: tuple[str, ...],
) -> None:
    receipt = _receipt()
    target: object = receipt
    for part in path[:-1]:
        assert isinstance(target, dict)
        target = target[part]
    assert isinstance(target, dict)
    target[path[-1]] = " \t\n "

    with pytest.raises(ValidationError):
        _validate(receipt)


def test_receipt_trims_required_strings() -> None:
    receipt = _receipt()
    metadata = receipt["product_metadata"]
    assert isinstance(metadata, dict)
    metadata["title"] = "  EnterpriseOps \t"

    validated = _validate(receipt)

    assert validated.product_metadata.title == "EnterpriseOps"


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


@pytest.mark.parametrize("field", ["evidence_digest", "match"])
def test_metadata_value_requires_digest_pinned_exact_utf8_match_contract(
    field: str,
) -> None:
    receipt = _receipt()
    metadata = receipt["product_metadata"]
    assert isinstance(metadata, dict)
    category = metadata["category"]
    assert isinstance(category, dict)
    category.pop(field)

    with pytest.raises(ValidationError):
        _validate(receipt)


def test_metadata_value_rejects_unapproved_match_mode() -> None:
    receipt = _receipt()
    metadata = receipt["product_metadata"]
    assert isinstance(metadata, dict)
    category = metadata["category"]
    assert isinstance(category, dict)
    category["match"] = "utf8_contains"

    with pytest.raises(ValidationError):
        _validate(receipt)


@pytest.mark.parametrize(
    "decision,findings",
    [
        (
            "pass",
            (
                AdmissionFinding(
                    code="source_inventory:missing", detail="source missing"
                ),
            ),
        ),
        ("blocked", ()),
    ],
)
def test_admission_report_decision_and_findings_must_agree(
    decision: str,
    findings: tuple[AdmissionFinding, ...],
) -> None:
    with pytest.raises(ValueError, match="decision and findings"):
        build_admission_report(
            decision=decision,  # type: ignore[arg-type]
            receipt_path=None,
            receipt_digest=None,
            findings=findings,
        )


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


def test_full_admission_report_projects_approved_metadata_and_task_trees(
    tmp_path: Path,
) -> None:
    definition, _ = _write_valid_catalog(tmp_path)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert report.product_metadata is not None
    assert report.product_metadata.title == "EnterpriseOps"
    assert report.product_metadata.summary == "Browser-based service-management tasks."
    assert report.product_metadata.domain is None
    assert report.product_metadata.category == "service-management"
    assert report.product_metadata.source_publication_date == "2025-04-01"
    assert report.source_manifest_digest == _digest(
        (tmp_path / "enterpriseops/tasks/dataset.toml").read_bytes()
    )
    assert [(tree.identity, tree.digest) for tree in report.task_trees] == [
        ("enterpriseops/incident-1", _conversion_index_row()["task_tree_digest"])
    ]
    document = json.loads(report.report_bytes)
    assert document["product_metadata"]["domain"] is None
    assert document["source_manifest_digest"] == report.source_manifest_digest
    assert document["task_trees"][0]["identity"] == "enterpriseops/incident-1"


def test_admission_report_from_document_round_trips_a_full_report(
    tmp_path: Path,
) -> None:
    """The document `prepare` would persist reconstructs the identical report."""
    definition, _ = _write_valid_catalog(tmp_path)
    report = validate_dataset_admission(tmp_path, definition, mode="full")

    reconstructed = admission_report_from_document(json.loads(report.report_bytes))

    assert reconstructed == report


def test_admission_report_from_document_round_trips_a_minimal_blocked_report() -> None:
    report = build_admission_report(
        decision="blocked",
        receipt_path=PurePosixPath("enterpriseops/admission.json"),
        receipt_digest="sha256:" + "a" * 64,
        findings=(AdmissionFinding(code="source_inventory:missing", detail="x"),),
    )

    reconstructed = admission_report_from_document(json.loads(report.report_bytes))

    assert reconstructed == report
    assert reconstructed.product_metadata is None
    assert reconstructed.task_trees == ()
    assert reconstructed.license_evidence == ()


@pytest.mark.parametrize(
    "document",
    [
        None,
        "not a document",
        [],
        {},
        {"decision": "pass"},
        {"decision": "maybe", "findings": []},
        {"decision": "pass", "findings": "not a list"},
        {"decision": "pass", "findings": [{"code": "x"}]},
        {"decision": "pass", "findings": [], "product_metadata": {"title": "x"}},
        {"decision": "pass", "findings": [], "task_trees": [{"identity": "x"}]},
        {"decision": "pass", "findings": [], "license_evidence": [{"path": "x"}]},
        # A contradiction build_admission_report refuses but nothing here
        # re-checks structurally: a "pass" decision with real findings.
        {"decision": "pass", "findings": [{"code": "x", "detail": "y"}]},
        # A receipt digest that isn't `sha256:<64 hex>`, stored as opaque text.
        {
            "decision": "blocked",
            "findings": [{"code": "x", "detail": "y"}],
            "receipt_digest": "not-a-real-digest",
        },
        # A host path smuggled into a finding's evidence_path.
        {
            "decision": "blocked",
            "findings": [{"code": "x", "detail": "y", "evidence_path": "/etc/passwd"}],
        },
    ],
)
def test_admission_report_from_document_refuses_malformed_shapes(
    document: object,
) -> None:
    with pytest.raises(AdmissionReportCorrupt):
        admission_report_from_document(document)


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

    assert report.findings == ()
    assert report.decision == "pass"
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


def test_sync_validation_rejects_symlinked_catalog_root_ancestor(
    tmp_path: Path,
) -> None:
    real_parent = tmp_path / "real-parent"
    catalog_root = real_parent / "catalog"
    definition, _ = _write_valid_catalog(catalog_root)
    linked_parent = tmp_path / "linked-parent"
    linked_parent.symlink_to(real_parent, target_is_directory=True)

    report = validate_dataset_admission(
        linked_parent / "catalog", definition, mode="sync"
    )

    assert _codes(report) == ["admission_receipt:missing"]


def test_sync_validation_does_not_follow_receipt_swapped_during_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    definition, _ = _write_valid_catalog(tmp_path)
    receipt_path = tmp_path / "enterpriseops" / "admission.json"
    outside_path = tmp_path / "outside.json"
    real_open = os.open
    swapped = False

    def racing_open(
        path: str | bytes,
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        nonlocal swapped
        if path == "admission.json" and dir_fd is not None and not swapped:
            swapped = True
            receipt_path.rename(outside_path)
            receipt_path.symlink_to(outside_path)
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", racing_open)

    report = validate_dataset_admission(tmp_path, definition, mode="sync")

    assert swapped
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


def test_license_evidence_is_empty_without_declared_artifacts(tmp_path: Path) -> None:
    """Baseline for ticket 134 P2-a: no declared README/LICENSE stays empty."""
    definition, _ = _write_valid_catalog(tmp_path)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert report.decision == "pass"
    assert report.license_evidence == ()


def test_license_evidence_surfaces_declared_readme_and_license_digests(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    readme_bytes = (tmp_path / "enterpriseops" / "README.md").read_bytes()
    license_bytes = b"MIT License\n"
    (tmp_path / "enterpriseops" / "LICENSE").write_bytes(license_bytes)
    receipt["license_evidence"] = [
        {"digest": _digest(readme_bytes), "path": "enterpriseops/README.md"},
        {"digest": _digest(license_bytes), "path": "enterpriseops/LICENSE"},
    ]
    definition = _rewrite_receipt(tmp_path, definition, receipt)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert report.decision == "pass"
    assert set(report.license_evidence) == {
        ("enterpriseops/README.md", _digest(readme_bytes)),
        ("enterpriseops/LICENSE", _digest(license_bytes)),
    }


def test_license_evidence_blocks_on_digest_drift(tmp_path: Path) -> None:
    """An edit to a pinned LICENSE file after admission is caught (P2-a)."""
    definition, receipt = _write_valid_catalog(tmp_path)
    (tmp_path / "enterpriseops" / "LICENSE").write_bytes(b"MIT License\n")
    receipt["license_evidence"] = [
        {"digest": _digest(b"Apache License 2.0\n"), "path": "enterpriseops/LICENSE"}
    ]
    definition = _rewrite_receipt(tmp_path, definition, receipt)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert "license_evidence:digest_mismatch" in _codes(report)


def test_an_edited_readme_passes_and_the_report_carries_its_current_digest(
    tmp_path: Path,
) -> None:
    """A README edited since the receipt is no finding; its read digest is reported."""
    definition, receipt = _write_valid_catalog(tmp_path)
    edited = b"# Overview\n- License: MIT\n"
    (tmp_path / "enterpriseops" / "README.md").write_bytes(edited)
    receipt["license_evidence"] = [
        {
            "digest": _digest(b"# the README admission reviewed\n"),
            "path": "enterpriseops/README.md",
        }
    ]
    definition = _rewrite_receipt(tmp_path, definition, receipt)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert report.decision == "pass"
    assert report.license_evidence == (("enterpriseops/README.md", _digest(edited)),)


def test_license_evidence_blocks_on_a_missing_declared_file(tmp_path: Path) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    receipt["license_evidence"] = [
        {"digest": _digest(b"MIT License\n"), "path": "enterpriseops/LICENSE"}
    ]
    definition = _rewrite_receipt(tmp_path, definition, receipt)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert "license_evidence:missing_file" in _codes(report)


def test_license_evidence_blocks_when_file_changes_during_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file that mutates mid-read is an unstable read, not a pass (P2-a)."""
    definition, receipt = _write_valid_catalog(tmp_path)
    license_bytes = b"MIT License\n"
    (tmp_path / "enterpriseops" / "LICENSE").write_bytes(license_bytes)
    receipt["license_evidence"] = [
        {"digest": _digest(license_bytes), "path": "enterpriseops/LICENSE"}
    ]
    definition = _rewrite_receipt(tmp_path, definition, receipt)
    real_close = admission_module._close_regular

    def unstable_close(opened: admission_module._OpenedRegular) -> bool:
        real_close(opened)
        return opened.name != "LICENSE"

    monkeypatch.setattr(admission_module, "_close_regular", unstable_close)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert "license_evidence:missing_file" in _codes(report)
    assert _details(report, "license_evidence:missing_file") == [
        "declared license artifact changed during validation"
    ]


def test_license_evidence_path_outside_candidate_set_is_rejected_by_the_contract(
    tmp_path: Path,
) -> None:
    _, receipt = _write_valid_catalog(tmp_path)
    receipt["license_evidence"] = [
        {"digest": _digest(b"not a license file"), "path": "enterpriseops/NOTES.txt"}
    ]

    with pytest.raises(ValidationError):
        _validate(receipt)


def test_license_evidence_duplicate_paths_are_rejected_by_the_contract(
    tmp_path: Path,
) -> None:
    """One path declared twice is never legitimate evidence (P2)."""
    _, receipt = _write_valid_catalog(tmp_path)
    digest = _digest(b"MIT License\n")
    receipt["license_evidence"] = [
        {"digest": digest, "path": "enterpriseops/LICENSE"},
        {"digest": digest, "path": "enterpriseops/LICENSE"},
    ]

    with pytest.raises(ValidationError):
        _validate(receipt)


def test_license_evidence_over_the_aggregate_byte_budget_is_blocked(
    tmp_path: Path,
) -> None:
    """Many small files cannot evade the per-file cap by summing past it (P2)."""
    definition, receipt = _write_valid_catalog(tmp_path)
    (tmp_path / "enterpriseops" / "LICENSE").write_bytes(b"MIT License\n")
    (tmp_path / "enterpriseops" / "LICENSE.md").write_bytes(b"MIT License\n")
    receipt["license_evidence"] = [
        {"digest": _digest(b"MIT License\n"), "path": "enterpriseops/LICENSE"},
        {"digest": _digest(b"MIT License\n"), "path": "enterpriseops/LICENSE.md"},
    ]
    definition = _rewrite_receipt(tmp_path, definition, receipt)

    report = validate_dataset_admission(
        tmp_path,
        definition,
        mode="full",
        limits=ImportLimits(max_license_evidence_bytes=10),
    )

    assert "license_evidence:shape_mismatch" in _codes(report)


def test_license_evidence_nested_path_is_rejected_by_the_receipt_layout_check(
    tmp_path: Path,
) -> None:
    """A valid basename in the wrong location fails to parse, not silently (P2)."""
    definition, receipt = _write_valid_catalog(tmp_path)
    (tmp_path / "enterpriseops" / "docs").mkdir()
    (tmp_path / "enterpriseops" / "docs" / "LICENSE").write_bytes(b"MIT License\n")
    receipt["license_evidence"] = [
        {"digest": _digest(b"MIT License\n"), "path": "enterpriseops/docs/LICENSE"}
    ]
    definition = _rewrite_receipt(tmp_path, definition, receipt)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert report.decision == "blocked"
    assert "admission_receipt:identity_mismatch" in _codes(report)


@pytest.mark.parametrize(
    "tabular",
    [
        {"columns": ["category", "prompt", "task_id"], "row_count": 2},
        {"columns": ["category", "task_id"], "row_count": 1},
    ],
)
def test_full_validation_inspects_referenced_parquet_shape(
    tmp_path: Path, tabular: dict[str, object]
) -> None:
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
            "tabular": tabular,
        }
    )
    definition = _rewrite_receipt(tmp_path, definition, receipt)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert "source_inventory:shape_mismatch" in _codes(report)


def test_parquet_reader_propagates_missing_duckdb_dependency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source.parquet"
    source.write_bytes(b"not parquet")
    opened = _open_parquet_fixture(source)
    real_import = builtins.__import__

    def missing_duckdb(name, *args, **kwargs):
        if name == "duckdb":
            raise ImportError("duckdb is unavailable")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", missing_duckdb)
    try:
        with pytest.raises(ImportError, match="duckdb is unavailable"):
            admission_module._parquet_rows(opened)
    finally:
        admission_module._close_regular(opened)


@pytest.mark.parametrize(
    "error_type", [MemoryError, OSError, KeyboardInterrupt, RuntimeError]
)
def test_parquet_reader_propagates_unexpected_runtime_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error_type: type[BaseException],
) -> None:
    import duckdb

    source = tmp_path / "source.parquet"
    source.write_bytes(b"not parquet")
    opened = _open_parquet_fixture(source)

    def fail_connect(*args, **kwargs):
        raise error_type("unexpected runtime failure")

    monkeypatch.setattr(duckdb, "connect", fail_connect)
    try:
        with pytest.raises(error_type, match="unexpected runtime failure"):
            admission_module._parquet_rows(opened)
    finally:
        admission_module._close_regular(opened)


def test_full_validation_reports_duckdb_parquet_resource_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import duckdb

    definition, receipt = _write_valid_catalog(tmp_path)
    _replace_source_with_parquet(tmp_path, receipt, [_source_jsonl_row()])
    row = _conversion_index_row()
    row["source_artifact"] = "enterpriseops/source/tasks.parquet"
    definition = _rewrite_conversion_index(tmp_path, definition, receipt, [row])

    def exhaust_duckdb(*_args, **_kwargs):
        raise duckdb.OutOfMemoryException("duckdb resource exhausted")

    monkeypatch.setattr(duckdb, "connect", exhaust_duckdb)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert "Parquet validation exceeded DuckDB resource limits" in _details(
        report, "source_inventory:shape_mismatch"
    )


def test_parquet_reader_treats_invalid_parquet_data_as_unreadable(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.parquet"
    source.write_bytes(b"not parquet")
    opened = _open_parquet_fixture(source)
    try:
        assert admission_module._parquet_rows(opened) is None
    finally:
        admission_module._close_regular(opened)


def test_parquet_reader_streams_without_materializing_the_full_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import duckdb

    source = tmp_path / "source.parquet"
    writer = duckdb.connect(":memory:")
    try:
        writer.execute(
            "COPY (SELECT value FROM (VALUES (1), (2)) AS rows(value)) "
            "TO ? (FORMAT PARQUET)",
            [str(source)],
        )
    finally:
        writer.close()
    real_connection = duckdb.connect(":memory:")
    fetchone_calls = 0
    queries: list[tuple[str, object]] = []

    class GuardedCursor:
        @property
        def description(self):
            return real_connection.description

        def fetchone(self):
            nonlocal fetchone_calls
            fetchone_calls += 1
            return real_connection.fetchone()

        def fetchall(self):
            raise AssertionError("Parquet admission must not call fetchall")

    class GuardedConnection:
        def execute(self, query, parameters):
            queries.append((query, parameters))
            real_connection.execute(query, parameters)
            return GuardedCursor()

        def close(self):
            real_connection.close()

    monkeypatch.setattr(
        duckdb, "connect", lambda *_args, **_kwargs: GuardedConnection()
    )
    opened = _open_parquet_fixture(source)
    try:
        rows = admission_module._parquet_rows(opened)
        iterator = iter(rows)

        assert next(iterator) == {"value": 1}
        assert fetchone_calls == 1
        assert queries[0] == (
            "SET memory_limit = ?",
            [f"{ImportLimits().max_source_validation_bytes}B"],
        )
    finally:
        close = getattr(locals().get("iterator"), "close", None)
        if close is not None:
            close()
        admission_module._close_regular(opened)


def test_full_validation_bounds_parquet_source_rows_by_max_tasks(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    _replace_source_with_parquet(
        tmp_path,
        receipt,
        [_source_jsonl_row("incident-1"), _source_jsonl_row("incident-2")],
    )
    row = _conversion_index_row()
    row["source_artifact"] = "enterpriseops/source/tasks.parquet"
    definition = _rewrite_conversion_index(tmp_path, definition, receipt, [row])

    report = validate_dataset_admission(
        tmp_path,
        definition,
        mode="full",
        limits=ImportLimits(max_tasks=1),
    )

    assert "source rows exceed max_tasks" in _details(
        report, "source_inventory:shape_mismatch"
    )


def test_full_validation_bounds_decoded_parquet_source_bytes(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    source_row = {**_source_jsonl_row(), "prompt": "A" * 20_000}
    source_bytes = _replace_source_with_parquet(tmp_path, receipt, [source_row])
    decoded_bytes = len(_canonical_source_bytes(source_row))
    assert len(source_bytes) < decoded_bytes
    row = _conversion_index_row()
    row["source_artifact"] = "enterpriseops/source/tasks.parquet"
    definition = _rewrite_conversion_index(tmp_path, definition, receipt, [row])

    report = validate_dataset_admission(
        tmp_path,
        definition,
        mode="full",
        limits=ImportLimits(max_source_validation_bytes=len(source_bytes) + 1),
    )

    assert "decoded source rows exceed max_source_validation_bytes" in _details(
        report, "source_inventory:shape_mismatch"
    )


def test_full_validation_reads_wildcard_shaped_parquet_path_as_one_literal_file(
    tmp_path: Path,
) -> None:
    import duckdb

    definition, receipt = _write_valid_catalog(tmp_path)
    source_directory = tmp_path / "enterpriseops" / "source"
    literal_path = source_directory / "tasks[12].parquet"
    temporary_path = source_directory / "literal.parquet"
    connection = duckdb.connect(":memory:")
    try:
        connection.execute(
            """
            COPY (
                SELECT
                    'service-management' AS category,
                    'Resolve the assigned incident.' AS prompt,
                    '2025-04-01' AS source_publication_date,
                    'incident-1' AS task_id
            ) TO ? (FORMAT PARQUET)
            """,
            [str(temporary_path)],
        )
        temporary_path.rename(literal_path)
        for name in ("tasks1.parquet", "tasks2.parquet"):
            connection.execute(
                "COPY (SELECT * FROM range(3)) TO ? (FORMAT PARQUET)",
                [str(source_directory / name)],
            )
    finally:
        connection.close()
    literal_bytes = literal_path.read_bytes()
    source_inventory = receipt["source_inventory"]
    assert isinstance(source_inventory, dict)
    artifacts = source_inventory["artifacts"]
    assert isinstance(artifacts, list)
    artifact = artifacts[0]
    assert isinstance(artifact, dict)
    artifact.update(
        {
            "digest": _digest(literal_bytes),
            "media_type": "application/vnd.apache.parquet",
            "path": "enterpriseops/source/tasks[12].parquet",
            "size_bytes": len(literal_bytes),
        }
    )
    _waive_evidenced_product_metadata(receipt)
    row = _conversion_index_row()
    row["source_artifact"] = "enterpriseops/source/tasks[12].parquet"
    definition = _rewrite_conversion_index(tmp_path, definition, receipt, [row])

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert report.decision == "pass"
    assert report.findings == ()


def test_full_validation_canonicalizes_supported_typed_parquet_values(
    tmp_path: Path,
) -> None:
    import duckdb

    definition, receipt = _write_valid_catalog(tmp_path)
    source_path = tmp_path / "enterpriseops" / "source" / "typed.parquet"
    connection = duckdb.connect(":memory:")
    try:
        connection.execute(
            """
            COPY (
                SELECT
                    'service-management' AS category,
                    'Resolve the assigned incident.' AS prompt,
                    '2025-04-01' AS source_publication_date,
                    'incident-1' AS task_id,
                    12.340::DECIMAL(6, 3) AS amount,
                    DATE '2026-08-29' AS event_date,
                    TIMESTAMP '2026-08-29 12:34:56' AS event_time,
                    BLOB '\\x00\\xFF' AS payload
            ) TO ? (FORMAT PARQUET)
            """,
            [str(source_path)],
        )
    finally:
        connection.close()
    source_bytes = source_path.read_bytes()
    source_row = {
        **_source_jsonl_row(),
        "amount": Decimal("12.340"),
        "event_date": date(2026, 8, 29),
        "event_time": datetime(2026, 8, 29, 12, 34, 56),
        "payload": b"\x00\xff",
    }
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
            "path": "enterpriseops/source/typed.parquet",
            "size_bytes": len(source_bytes),
            "tabular": {
                "columns": [
                    "category",
                    "prompt",
                    "source_publication_date",
                    "task_id",
                    "amount",
                    "event_date",
                    "event_time",
                    "payload",
                ],
                "row_count": 1,
            },
        }
    )
    contract = receipt["conversion_contract"]
    assert isinstance(contract, dict)
    fields = contract["fields"]
    assert isinstance(fields, list)
    fields.extend(
        {"disposition": "metadata", "source": field}
        for field in ("amount", "event_date", "event_time", "payload")
    )
    _waive_evidenced_product_metadata(receipt)
    row = _conversion_index_row()
    row["source_artifact"] = "enterpriseops/source/typed.parquet"
    row["source_values_digest"] = _digest(_canonical_source_bytes(source_row))
    definition = _rewrite_conversion_index(tmp_path, definition, receipt, [row])

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert report.findings == ()
    assert report.decision == "pass"


def test_full_validation_uses_one_descriptor_for_parquet_bytes_and_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import duckdb

    definition, receipt = _write_valid_catalog(tmp_path)
    source_directory = tmp_path / "enterpriseops" / "source"
    source_path = source_directory / "race.parquet"
    replacement_path = source_directory / "replacement.parquet"
    connection = duckdb.connect(":memory:")
    query = """
        SELECT
            'service-management' AS category,
            'Resolve the assigned incident.' AS prompt,
            'incident-1' AS task_id
    """
    try:
        connection.execute(
            f"COPY ({query}) TO ? (FORMAT PARQUET, COMPRESSION SNAPPY)",
            [str(source_path)],
        )
        connection.execute(
            f"COPY ({query}) TO ? (FORMAT PARQUET, COMPRESSION ZSTD)",
            [str(replacement_path)],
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
            "path": "enterpriseops/source/race.parquet",
            "size_bytes": len(source_bytes),
        }
    )
    metadata = receipt["product_metadata"]
    assert isinstance(metadata, dict)
    for field in ("category", "source_publication_date"):
        value = metadata[field]
        assert isinstance(value, dict)
        value["evidence_path"] = "enterpriseops/source/race.parquet"
    row = _conversion_index_row()
    row["source_artifact"] = "enterpriseops/source/race.parquet"
    definition = _rewrite_conversion_index(tmp_path, definition, receipt, [row])
    real_close = admission_module._close_regular
    close_count = 0
    original_path = source_directory / "original.parquet"
    changed_path = source_directory / "changed.parquet"

    def racing_close(opened: admission_module._OpenedRegular) -> bool:
        nonlocal close_count
        unchanged = real_close(opened)
        if opened.name == "race.parquet":
            close_count += 1
            if close_count == 1:
                source_path.rename(original_path)
                replacement_path.rename(source_path)
            elif close_count == 2:
                source_path.rename(changed_path)
                original_path.rename(source_path)
        return unchanged

    monkeypatch.setattr(admission_module, "_close_regular", racing_close)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert "metadata:category_missing" in _codes(report)


def test_full_validation_refuses_oversized_source_before_materializing_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    definition, _ = _write_valid_catalog(tmp_path)
    real_read_opened = admission_module._read_opened

    def guarded_read(opened: admission_module._OpenedRegular) -> bytes | None:
        if opened.name == "tasks.jsonl":
            raise AssertionError("oversized source was materialized")
        return real_read_opened(opened)

    monkeypatch.setattr(admission_module, "_read_opened", guarded_read)

    report = validate_dataset_admission(
        tmp_path,
        definition,
        mode="full",
        limits=ImportLimits(max_source_validation_bytes=32),
    )

    assert any(
        "max_source_validation_bytes" in detail
        for detail in _details(report, "source_inventory:shape_mismatch")
    )


def test_full_validation_reports_nonfinite_source_value_and_later_evidence(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    source_row = {**_source_jsonl_row(), "prompt": float("nan")}
    source_bytes = _canonical_bytes(source_row)
    source_path = tmp_path / "enterpriseops" / "source" / "tasks.jsonl"
    source_path.write_bytes(source_bytes)
    source_inventory = receipt["source_inventory"]
    assert isinstance(source_inventory, dict)
    artifacts = source_inventory["artifacts"]
    assert isinstance(artifacts, list)
    artifact = artifacts[0]
    assert isinstance(artifact, dict)
    artifact["digest"] = _digest(source_bytes)
    artifact["size_bytes"] = len(source_bytes)
    nop_path = tmp_path / "enterpriseops" / "evidence" / "nop.json"
    nop_path.write_bytes(nop_path.read_bytes() + b" ")
    definition = _rewrite_receipt(tmp_path, definition, receipt)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert {
        "conversion_index:coverage_mismatch",
        "execution_evidence:nop_incomplete",
    }.issubset(_codes(report))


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


def test_full_validation_requires_every_declared_source_artifact_member(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    supplemental_row = {"case_id": 7, "note": "retained metadata"}
    supplemental_bytes = _canonical_bytes(supplemental_row)
    supplemental_path = tmp_path / "enterpriseops" / "source" / "supplemental.jsonl"
    supplemental_path.write_bytes(supplemental_bytes)
    source_inventory = receipt["source_inventory"]
    assert isinstance(source_inventory, dict)
    artifacts = source_inventory["artifacts"]
    assert isinstance(artifacts, list)
    artifacts.append(
        {
            "digest": _digest(supplemental_bytes),
            "identity_fields": ["case_id"],
            "member_mode": "rows",
            "media_type": "application/x-ndjson",
            "path": "enterpriseops/source/supplemental.jsonl",
            "size_bytes": len(supplemental_bytes),
        }
    )
    contract = receipt["conversion_contract"]
    assert isinstance(contract, dict)
    fields = contract["fields"]
    assert isinstance(fields, list)
    fields.extend(
        [
            {"disposition": "metadata", "source": "case_id"},
            {"disposition": "metadata", "source": "note"},
        ]
    )
    definition = _rewrite_receipt(tmp_path, definition, receipt)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert any(
        "declared source member" in detail
        for detail in _details(report, "conversion_index:coverage_mismatch")
    )


def test_full_validation_requires_conversion_index_for_opaque_artifact(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    payload = b"\x00\xffopaque-source"
    payload_path = tmp_path / "enterpriseops" / "source" / "payload.bin"
    payload_path.write_bytes(payload)
    source_inventory = receipt["source_inventory"]
    assert isinstance(source_inventory, dict)
    artifacts = source_inventory["artifacts"]
    assert isinstance(artifacts, list)
    artifacts.append(
        {
            "digest": _digest(payload),
            "member_mode": "opaque",
            "media_type": "application/octet-stream",
            "path": "enterpriseops/source/payload.bin",
            "size_bytes": len(payload),
        }
    )
    definition = _rewrite_receipt(tmp_path, definition, receipt)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert any(
        "declared source member" in detail
        for detail in _details(report, "conversion_index:coverage_mismatch")
    )


def test_full_validation_accepts_digest_indexed_opaque_artifact(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    payload = b"\x00\xffopaque-source"
    payload_digest = _digest(payload)
    payload_logical = "enterpriseops/source/payload.bin"
    (tmp_path / payload_logical).write_bytes(payload)
    source_inventory = receipt["source_inventory"]
    assert isinstance(source_inventory, dict)
    artifacts = source_inventory["artifacts"]
    assert isinstance(artifacts, list)
    artifacts[:] = [
        {
            "digest": payload_digest,
            "member_mode": "opaque",
            "media_type": "application/octet-stream",
            "path": payload_logical,
            "size_bytes": len(payload),
        }
    ]
    contract = receipt["conversion_contract"]
    assert isinstance(contract, dict)
    contract["fields"] = []
    _waive_evidenced_product_metadata(receipt)
    row = _conversion_index_row()
    row["source_artifact"] = payload_logical
    row["source_identity"] = payload_digest
    row["source_values_digest"] = payload_digest
    definition = _rewrite_conversion_index(tmp_path, definition, receipt, [row])

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert report.findings == ()
    assert report.decision == "pass"


def test_full_validation_does_not_infer_row_format_from_filename(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    source_inventory = receipt["source_inventory"]
    assert isinstance(source_inventory, dict)
    artifacts = source_inventory["artifacts"]
    assert isinstance(artifacts, list)
    artifact = artifacts[0]
    assert isinstance(artifact, dict)
    artifact["media_type"] = "application/octet-stream"
    definition = _rewrite_receipt(tmp_path, definition, receipt)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert "source_inventory:shape_mismatch" in _codes(report)


def test_full_validation_uses_declared_multifield_nonstring_source_identity(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    source_row = {
        "active": True,
        "category": "service-management",
        "partition": 7,
        "prompt": "Resolve the assigned incident.",
    }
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
            "identity_fields": ["partition", "active"],
            "size_bytes": len(source_bytes),
            "tabular": {
                "columns": ["active", "category", "partition", "prompt"],
                "row_count": 1,
            },
        }
    )
    contract = receipt["conversion_contract"]
    assert isinstance(contract, dict)
    fields = contract["fields"]
    assert isinstance(fields, list)
    fields.extend(
        [
            {"disposition": "metadata", "source": "active"},
            {"disposition": "metadata", "source": "partition"},
        ]
    )
    row = _conversion_index_row()
    row.update(
        {
            "source_artifact": "enterpriseops/source/tasks.jsonl",
            "source_identity": _source_member_identity(
                source_row, "partition", "active"
            ),
            "source_values_digest": _digest(_canonical_source_bytes(source_row)),
        }
    )
    _waive_evidenced_product_metadata(receipt)
    definition = _rewrite_conversion_index(tmp_path, definition, receipt, [row])

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert report.decision == "pass"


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


def test_full_validation_requires_digest_source_member_identity(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    row = {**_conversion_index_row(), "source_identity": "incident-1"}
    definition = _rewrite_conversion_index(tmp_path, definition, receipt, [row])

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert any(
        "malformed" in detail
        for detail in _details(report, "conversion_index:coverage_mismatch")
    )


def test_full_validation_rejects_unsorted_conversion_index_rows(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    later = {
        **_conversion_index_row(),
        "source_identity": "sha256:" + "f" * 64,
    }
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


def _make_multistep(
    catalog_root: Path,
    definition: DatasetPipelineDefinition,
    receipt: dict[str, object],
    *,
    first_step_text: str | None = None,
    declare: bool = True,
    stale_root: bool = False,
) -> DatasetPipelineDefinition:
    """Drop the root instruction.md; steps b/a prove 'first' is the sorted first."""
    task_root = catalog_root / "enterpriseops" / "tasks" / "incident-1"
    first = str(_harbor_task()["instruction"])
    (task_root / "instruction.md").unlink()
    task_toml = _task_toml() + (
        b'\n[[steps]]\nname = "a"\n\n[[steps]]\nname = "b"\n' if declare else b""
    )
    files = {
        "task.toml": task_toml,
        "tests/test.sh": b"#!/bin/sh\nexit 0\n",
        "steps/b/instruction.md": b"second step",
        "steps/a/instruction.md": (first_step_text or first).encode("utf-8"),
    }
    if stale_root:
        files["instruction.md"] = b"stale root prompt"
        (task_root / "instruction.md").write_bytes(files["instruction.md"])
    for path in ("steps/b", "steps/a"):
        (task_root / path).mkdir(parents=True)
    for path in ("steps/b/instruction.md", "steps/a/instruction.md"):
        (task_root / path).write_bytes(files[path])
    (task_root / "task.toml").write_bytes(task_toml)
    row = _conversion_index_row()
    row["task_tree_digest"] = _task_tree_digest(files)
    return _rewrite_conversion_index(catalog_root, definition, receipt, [row])


def test_full_validation_admits_multistep_first_step_instruction(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    definition = _make_multistep(tmp_path, definition, receipt)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert _details(report, "conversion_index:coverage_mismatch") == []


def test_full_validation_rejects_multistep_first_step_digest_mismatch(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    definition = _make_multistep(
        tmp_path, definition, receipt, first_step_text="Different first step"
    )

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert any(
        "instruction digest" in detail
        for detail in _details(report, "conversion_index:coverage_mismatch")
    )


def test_full_validation_rejects_step_files_task_toml_does_not_declare(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    definition = _make_multistep(tmp_path, definition, receipt, declare=False)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert any(
        "instruction digest" in detail
        for detail in _details(report, "conversion_index:coverage_mismatch")
    )


def test_full_validation_ignores_a_stale_root_file_once_steps_are_declared(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    definition = _make_multistep(tmp_path, definition, receipt, stale_root=True)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert _details(report, "conversion_index:coverage_mismatch") == []


def test_full_validation_blocks_instead_of_crashing_on_a_nul_step_name(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    definition = _make_multistep(tmp_path, definition, receipt)
    toml = tmp_path / "enterpriseops" / "tasks" / "incident-1" / "task.toml"
    toml.write_bytes(toml.read_bytes() + b'\n[[steps]]\nname = "a\\u0000b"\n')

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert any(
        "instruction digest" in detail
        for detail in _details(report, "conversion_index:coverage_mismatch")
    )


def test_full_validation_rejects_a_missing_later_declared_step_instruction(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    definition = _make_multistep(tmp_path, definition, receipt)
    task_root = tmp_path / "enterpriseops" / "tasks" / "incident-1"
    (task_root / "steps" / "b" / "instruction.md").unlink()

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert any(
        "instruction digest" in detail
        for detail in _details(report, "conversion_index:coverage_mismatch")
    )


def test_full_validation_rejects_a_missing_first_declared_step_instruction(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    definition = _make_multistep(tmp_path, definition, receipt)
    task_root = tmp_path / "enterpriseops" / "tasks" / "incident-1"
    first = (task_root / "steps" / "a" / "instruction.md").read_bytes()
    (task_root / "steps" / "a" / "instruction.md").unlink()
    (task_root / "steps" / "b" / "instruction.md").write_bytes(first)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert any(
        "instruction digest" in detail
        for detail in _details(report, "conversion_index:coverage_mismatch")
    )


def test_full_validation_rejects_task_without_any_instruction(
    tmp_path: Path,
) -> None:
    definition, _ = _write_valid_catalog(tmp_path)
    (tmp_path / "enterpriseops" / "tasks" / "incident-1" / "instruction.md").unlink()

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
    row[reference_field] = [
        {
            "digest": "sha256:" + "0" * 64,
            "path": logical_path,
            "source_field": "category",
        }
    ]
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
        "task_file field output mapping" in detail
        for detail in _details(report, "conversion_index:coverage_mismatch")
    )


@pytest.mark.parametrize(
    "disposition,reference_field",
    [("task_file", "task_files"), ("grader_only", "grader_only")],
)
def test_full_validation_requires_each_field_output_mapping(
    tmp_path: Path, disposition: str, reference_field: str
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    contract = receipt["conversion_contract"]
    assert isinstance(contract, dict)
    fields = contract["fields"]
    assert isinstance(fields, list)
    for field in fields[:2]:
        assert isinstance(field, dict)
        field["disposition"] = disposition
    logical_path = f"enterpriseops/tasks/incident-1/{reference_field}.txt"
    reference_bytes = b"one mapped field"
    (tmp_path / logical_path).write_bytes(reference_bytes)
    row = _conversion_index_row()
    row[reference_field] = [
        {
            "digest": _digest(reference_bytes),
            "path": logical_path,
            "source_field": "category",
        }
    ]
    definition = _rewrite_conversion_index(tmp_path, definition, receipt, [row])

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert any(
        "field output mapping" in detail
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


def test_full_validation_compares_full_task_identities_not_basenames(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    task = {**_harbor_task(), "name": "otherorg/incident-1"}
    task_index_bytes = _canonical_bytes([task])
    (tmp_path / "enterpriseops" / "task-index.json").write_bytes(task_index_bytes)
    output = receipt["output_inventory"]
    assert isinstance(output, dict)
    output["task_index_digest"] = _digest(task_index_bytes)
    output["task_identity_digest"] = _task_identity_digest("incident-1")
    definition = _rewrite_receipt(tmp_path, definition, receipt)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert any(
        "identity set" in detail
        for detail in _details(report, "output_inventory:task_count_mismatch")
    )


def test_full_validation_accepts_identity_namespace_distinct_from_dataset_slug(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    old_root = tmp_path / "enterpriseops"
    new_root = tmp_path / "aa-briefcase-lite"
    old_root.rename(new_root)
    manifest_bytes = _manifest_bytes("incident-1").replace(
        b"enterpriseops/incident-1", b"aa-briefcase/incident-1"
    )
    (new_root / "tasks" / "dataset.toml").write_bytes(manifest_bytes)
    task = {**_harbor_task(), "name": "aa-briefcase/incident-1"}
    task_index_bytes = _canonical_bytes([task])
    (new_root / "task-index.json").write_bytes(task_index_bytes)
    identity = receipt["identity"]
    assert isinstance(identity, dict)
    identity.update(
        {
            "catalog_dataset_id": "aa-briefcase/aa-briefcase-lite",
            "manifest_path": "aa-briefcase-lite/tasks/dataset.toml",
            "task_index_path": "aa-briefcase-lite/task-index.json",
        }
    )
    source_inventory = receipt["source_inventory"]
    assert isinstance(source_inventory, dict)
    artifacts = source_inventory["artifacts"]
    assert isinstance(artifacts, list)
    artifact = artifacts[0]
    assert isinstance(artifact, dict)
    artifact["path"] = "aa-briefcase-lite/source/tasks.jsonl"
    conversion = receipt["conversion_index"]
    assert isinstance(conversion, dict)
    conversion["path"] = "aa-briefcase-lite/conversion-index.jsonl"
    metadata = receipt["product_metadata"]
    assert isinstance(metadata, dict)
    for field_name in ("category", "source_publication_date"):
        field = metadata[field_name]
        assert isinstance(field, dict)
        field["evidence_path"] = "aa-briefcase-lite/source/tasks.jsonl"
    output = receipt["output_inventory"]
    assert isinstance(output, dict)
    output["manifest_digest"] = _digest(manifest_bytes)
    output["task_index_digest"] = _digest(task_index_bytes)
    output["task_identity_digest"] = _task_identity_digest("aa-briefcase/incident-1")
    conversion_row = _conversion_index_row()
    conversion_row.update(
        {
            "harbor_name": "aa-briefcase/incident-1",
            "source_artifact": "aa-briefcase-lite/source/tasks.jsonl",
        }
    )
    conversion_bytes = _canonical_bytes(conversion_row)
    (new_root / "conversion-index.jsonl").write_bytes(conversion_bytes)
    conversion["digest"] = _digest(conversion_bytes)
    evidence = receipt["execution_evidence"]
    assert isinstance(evidence, dict)
    for kind in ("nop", "oracle"):
        summary = {
            "kind": kind,
            "status": "passed",
            "task_ids": ["aa-briefcase/incident-1"],
        }
        summary_bytes = _canonical_bytes(summary)
        (new_root / "evidence" / f"{kind}.json").write_bytes(summary_bytes)
        reference = evidence[kind]
        assert isinstance(reference, dict)
        reference.update(
            {
                "digest": _digest(summary_bytes),
                "path": f"aa-briefcase-lite/evidence/{kind}.json",
            }
        )
    real_agents = evidence["real_agents"]
    assert isinstance(real_agents, list)
    for reference, summary in zip(real_agents, _real_agent_summaries(), strict=True):
        assert isinstance(reference, dict)
        summary["task_id"] = "aa-briefcase/incident-1"
        summary_bytes = _canonical_bytes(summary)
        filename = f"{summary['agent']}.json"
        (new_root / "evidence" / filename).write_bytes(summary_bytes)
        reference.update(
            {
                "digest": _digest(summary_bytes),
                "path": f"aa-briefcase-lite/evidence/{filename}",
            }
        )
    receipt_bytes = _canonical_bytes(receipt)
    (new_root / "admission.json").write_bytes(receipt_bytes)
    definition = definition.model_copy(
        update={
            "catalog_dataset_id": "aa-briefcase/aa-briefcase-lite",
            "dataset_root": PurePosixPath("aa-briefcase-lite"),
            "tasks_path": PurePosixPath("aa-briefcase-lite/tasks"),
            "manifest_path": PurePosixPath("aa-briefcase-lite/tasks/dataset.toml"),
            "task_index_path": PurePosixPath("aa-briefcase-lite/task-index.json"),
            "admission_path": PurePosixPath("aa-briefcase-lite/admission.json"),
            "admission_digest": _digest(receipt_bytes),
        }
    )

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert report.decision == "pass"
    assert not any(
        "one-to-one" in detail
        for detail in _details(report, "output_inventory:task_count_mismatch")
    )


def _write_two_namespace_catalog(
    catalog_root: Path, second_identity: str
) -> DatasetPipelineDefinition:
    """A two-task catalog whose second task is named `second_identity`."""
    definition, receipt = _write_valid_catalog(catalog_root)
    definition = _add_task_from_existing_source(
        catalog_root, definition, receipt, "incident-2"
    )
    dataset_root = catalog_root / "enterpriseops"
    second_task = {**_harbor_task("incident-2"), "name": second_identity}
    second_task["source_task_id"] = "incident-1"
    manifest_bytes = _manifest_bytes("incident-1", "incident-2").replace(
        b"enterpriseops/incident-2", second_identity.encode()
    )
    task_index_bytes = _canonical_bytes([_harbor_task(), second_task])
    (dataset_root / "tasks" / "dataset.toml").write_bytes(manifest_bytes)
    (dataset_root / "task-index.json").write_bytes(task_index_bytes)
    output = receipt["output_inventory"]
    assert isinstance(output, dict)
    output.update(
        {
            "manifest_digest": _digest(manifest_bytes),
            "task_identity_digest": _task_identity_digest(
                "enterpriseops/incident-1", second_identity
            ),
            "task_index_digest": _digest(task_index_bytes),
        }
    )
    first_row = _conversion_index_row()
    second_row = _conversion_index_row("incident-2")
    second_row["harbor_name"] = second_identity
    for field in ("source_identity", "source_task_id", "source_values_digest"):
        second_row[field] = first_row[field]
    return _rewrite_conversion_index(
        catalog_root, definition, receipt, [first_row, second_row]
    )


def test_full_validation_admits_task_identities_in_two_namespaces(
    tmp_path: Path,
) -> None:
    """Identities in two namespaces with unique directories pass full admission."""
    definition = _write_two_namespace_catalog(tmp_path, "othernamespace/incident-2")

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert not any(
        "one-to-one" in detail
        for detail in _details(report, "output_inventory:task_count_mismatch")
    )
    assert report.decision == "pass", _codes(report)


def test_full_validation_refuses_a_directory_shared_across_namespaces(
    tmp_path: Path,
) -> None:
    """Two namespaces naming the same directory are refused as ambiguous."""
    definition = _write_two_namespace_catalog(tmp_path, "othernamespace/incident-1")

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert any(
        "one-to-one" in detail
        for detail in _details(report, "output_inventory:task_count_mismatch")
    )


def test_task_directory_map_maps_identities_across_namespaces() -> None:
    """Identities in two namespaces map to their directories."""
    identities = {
        "cvdp_agentic_code_generation_no_commercial/cvdp_agentic_adder_0001",
        "cvdp_nonagentic_code_generation_no_commercial/cvdp_copilot_adder_0002",
    }

    assert admission_module._task_directory_map(identities) == {  # noqa: SLF001
        "cvdp_agentic_code_generation_no_commercial/cvdp_agentic_adder_0001": (
            "cvdp_agentic_adder_0001"
        ),
        "cvdp_nonagentic_code_generation_no_commercial/cvdp_copilot_adder_0002": (
            "cvdp_copilot_adder_0002"
        ),
    }


@pytest.mark.parametrize(
    "task_identities",
    [
        {"aa-briefcase/incident-1", "aa-briefcase/nested/incident-2"},
        {"aa-briefcase/incident-1", "aa-briefcase/.."},
        {"aa-briefcase//incident-1"},
        {"aa-briefcase/./incident-1"},
        {"aa-briefcase/incident-1", "other/incident-1"},
    ],
    ids=[
        "extra-path-part",
        "dot-dot-part",
        "empty-part",
        "dot-part",
        "duplicate-directory",
    ],
)
def test_task_directory_map_rejects_ambiguous_identity_sets(
    task_identities: set[str],
) -> None:
    """Non-canonical identities and shared directory names are refused."""
    assert admission_module._task_directory_map(task_identities) is None  # noqa: SLF001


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
    "relative_path",
    [
        "task.toml",
        "tests/test.sh",
        "tests/additional-case.txt",
        "unreferenced.txt",
    ],
    ids=["task-config", "verifier", "tests", "unreferenced"],
)
def test_full_validation_binds_every_task_tree_byte(
    tmp_path: Path,
    relative_path: str,
) -> None:
    definition, _ = _write_valid_catalog(tmp_path)
    task_file = tmp_path / "enterpriseops" / "tasks" / "incident-1" / relative_path
    task_file.parent.mkdir(parents=True, exist_ok=True)
    original = task_file.read_bytes() if task_file.exists() else b""
    task_file.write_bytes(original + b"reviewed-byte-drift\n")

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert any(
        "task tree digest" in detail
        for detail in _details(report, "conversion_index:coverage_mismatch")
    )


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
        for finding_detail in _details(report, "output_inventory:limit_exceeded")
    )
    assert "output_inventory:task_count_mismatch" not in _codes(report)


def test_full_validation_names_the_oversized_task_and_its_size(
    tmp_path: Path,
) -> None:
    """The refusal names the task and bytes, not a generic task-count mismatch."""
    definition, _ = _write_valid_catalog(tmp_path)

    report = validate_dataset_admission(
        tmp_path,
        definition,
        mode="full",
        limits=ImportLimits(max_file_bytes=1024, max_task_bytes=8),
    )

    (detail,) = _details(report, "output_inventory:limit_exceeded")
    assert detail.startswith("task enterpriseops/incident-1 exceeds max_task_bytes")
    assert re.search(r"\d+ bytes > 8", detail)


def test_full_validation_applies_max_job_bytes_across_multiple_tasks(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    dataset_root = tmp_path / "enterpriseops"
    second_root = dataset_root / "tasks" / "incident-2"
    (second_root / "tests").mkdir(parents=True)
    (second_root / "instruction.md").write_text(
        str(_harbor_task("incident-2")["instruction"]), encoding="utf-8"
    )
    (second_root / "task.toml").write_text('name = "incident-2"\n', encoding="utf-8")
    (second_root / "tests" / "test.sh").write_text(
        "#!/bin/sh\nexit 0\n", encoding="utf-8"
    )
    source_rows = [_source_jsonl_row("incident-1"), _source_jsonl_row("incident-2")]
    source_bytes = b"".join(_canonical_bytes(row) for row in source_rows)
    (dataset_root / "source" / "tasks.jsonl").write_bytes(source_bytes)
    source_inventory = receipt["source_inventory"]
    assert isinstance(source_inventory, dict)
    artifacts = source_inventory["artifacts"]
    assert isinstance(artifacts, list)
    artifact = artifacts[0]
    assert isinstance(artifact, dict)
    artifact["digest"] = _digest(source_bytes)
    artifact["size_bytes"] = len(source_bytes)
    tabular = artifact["tabular"]
    assert isinstance(tabular, dict)
    tabular["row_count"] = 2
    manifest_bytes = _manifest_bytes("incident-1", "incident-2")
    (dataset_root / "tasks" / "dataset.toml").write_bytes(manifest_bytes)
    task_index_bytes = _canonical_bytes(
        [_harbor_task("incident-1"), _harbor_task("incident-2")]
    )
    (dataset_root / "task-index.json").write_bytes(task_index_bytes)
    output = receipt["output_inventory"]
    assert isinstance(output, dict)
    output["manifest_digest"] = _digest(manifest_bytes)
    output["task_index_digest"] = _digest(task_index_bytes)
    output["task_count"] = 2
    output["task_identity_digest"] = _task_identity_digest(
        "enterpriseops/incident-1", "enterpriseops/incident-2"
    )
    conversion = receipt["conversion_index"]
    assert isinstance(conversion, dict)
    conversion["source_identity_count"] = 2
    conversion["task_identity_count"] = 2
    for kind in ("nop", "oracle"):
        summary = {
            "kind": kind,
            "status": "passed",
            "task_ids": [
                "enterpriseops/incident-1",
                "enterpriseops/incident-2",
            ],
        }
        summary_bytes = _canonical_bytes(summary)
        (dataset_root / "evidence" / f"{kind}.json").write_bytes(summary_bytes)
        execution = receipt["execution_evidence"]
        assert isinstance(execution, dict)
        reference = execution[kind]
        assert isinstance(reference, dict)
        reference["digest"] = _digest(summary_bytes)
    definition = definition.model_copy(update={"task_count": 2})
    definition = _rewrite_conversion_index(
        tmp_path,
        definition,
        receipt,
        [_conversion_index_row("incident-1"), _conversion_index_row("incident-2")],
    )
    first_root = dataset_root / "tasks" / "incident-1"
    first_task_bytes = sum(
        path.stat().st_size for path in first_root.rglob("*") if path.is_file()
    )

    report = validate_dataset_admission(
        tmp_path,
        definition,
        mode="full",
        limits=ImportLimits(
            max_file_bytes=1024,
            max_task_bytes=1024,
            max_job_bytes=first_task_bytes + 1,
        ),
    )

    assert any(
        "max_job_bytes" in detail
        for detail in _details(report, "output_inventory:limit_exceeded")
    )


def _task_tree_manifest_line(row: dict[str, object]) -> bytes:
    return json.dumps(
        row, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")


def _write_task_tree_manifest(
    catalog_root: Path, rows: list[dict[str, object]]
) -> dict[str, str]:
    """Writes the 254-D sidecar and returns {harbor_name: its own digest}.

    The declared digest covers the canonical line plus its trailing
    newline, matching every other canonical-json digest the receipt uses.
    """
    lines = [_task_tree_manifest_line(row) for row in rows]
    work_dir = catalog_root / "enterpriseops" / "_work"
    work_dir.mkdir(parents=True, exist_ok=True)
    (work_dir / "task-tree-manifests.jsonl").write_bytes(
        b"".join(line + b"\n" for line in lines)
    )
    return {
        str(row["harbor_name"]): _digest(line + b"\n")
        for row, line in zip(rows, lines, strict=True)
    }


def _task_manifest_files(task_root: Path, task_id: str) -> list[dict[str, object]]:
    """The 254-D manifest file entries matching `_conversion_index_row`'s
    own expected content for `task_id`, so the two stay reconcilable.
    """
    files = {
        "instruction.md": str(_harbor_task(task_id)["instruction"]).encode("utf-8"),
        "task.toml": _task_toml(task_id),
        "tests/test.sh": b"#!/bin/sh\nexit 0\n",
    }
    entries: list[dict[str, object]] = []
    for path, content in sorted(files.items()):
        stat_result = (task_root / path).stat()
        entries.append(
            {
                "path": path,
                "size": stat_result.st_size,
                "digest": _digest(content),
                "mtime_ns": stat_result.st_mtime_ns,
                "ctime_ns": stat_result.st_ctime_ns,
            }
        )
    return entries


def _incident_1_manifest_files(task_root: Path) -> list[dict[str, object]]:
    return _task_manifest_files(task_root, "incident-1")


def _incident_1_manifest_row(task_root: Path) -> dict[str, object]:
    return {
        "source_task_id": "incident-1",
        "harbor_name": "enterpriseops/incident-1",
        "files": _incident_1_manifest_files(task_root),
    }


def _admit_with_task_tree_manifest(
    tmp_path: Path,
) -> tuple[DatasetPipelineDefinition, Path]:
    """A valid catalog whose sole task carries a declared 254-D manifest."""
    definition, receipt = _write_valid_catalog(tmp_path)
    task_root = tmp_path / "enterpriseops" / "tasks" / "incident-1"
    row = _incident_1_manifest_row(task_root)
    digests = _write_task_tree_manifest(tmp_path, [row])
    conversion_row = _conversion_index_row()
    conversion_row["task_tree_manifest_digest"] = digests["enterpriseops/incident-1"]
    definition = _rewrite_conversion_index(
        tmp_path, definition, receipt, [conversion_row]
    )
    return definition, task_root


def test_full_validation_trusts_a_declared_manifest_without_rehashing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    definition, _ = _admit_with_task_tree_manifest(tmp_path)

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("full re-hash ran despite a declared manifest")

    monkeypatch.setattr(admission_module, "_directory_resources", forbidden)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert report.decision == "pass"


def test_full_validation_keys_the_manifest_by_harbor_name_not_source_task_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A many-to-one bundle repeats one `source_task_id` across harbor tasks
    (agentworldbench); the sidecar must join on `harbor_name` instead.
    """
    definition, receipt = _write_valid_catalog(tmp_path)
    dataset_root = tmp_path / "enterpriseops"
    second_root = dataset_root / "tasks" / "incident-2"
    (second_root / "tests").mkdir(parents=True)
    (second_root / "instruction.md").write_text(
        str(_harbor_task("incident-2")["instruction"]), encoding="utf-8"
    )
    (second_root / "task.toml").write_bytes(_task_toml("incident-2"))
    (second_root / "tests" / "test.sh").write_text(
        "#!/bin/sh\nexit 0\n", encoding="utf-8"
    )
    source_rows = [_source_jsonl_row("incident-1"), _source_jsonl_row("incident-2")]
    source_bytes = b"".join(_canonical_bytes(row) for row in source_rows)
    (dataset_root / "source" / "tasks.jsonl").write_bytes(source_bytes)
    source_inventory = receipt["source_inventory"]
    assert isinstance(source_inventory, dict)
    artifacts = source_inventory["artifacts"]
    assert isinstance(artifacts, list)
    artifact = artifacts[0]
    assert isinstance(artifact, dict)
    artifact["digest"] = _digest(source_bytes)
    artifact["size_bytes"] = len(source_bytes)
    tabular = artifact["tabular"]
    assert isinstance(tabular, dict)
    tabular["row_count"] = 2
    manifest_bytes = _manifest_bytes("incident-1", "incident-2")
    (dataset_root / "tasks" / "dataset.toml").write_bytes(manifest_bytes)
    task_index_bytes = _canonical_bytes(
        [_harbor_task("incident-1"), _harbor_task("incident-2")]
    )
    (dataset_root / "task-index.json").write_bytes(task_index_bytes)
    output = receipt["output_inventory"]
    assert isinstance(output, dict)
    output["manifest_digest"] = _digest(manifest_bytes)
    output["task_index_digest"] = _digest(task_index_bytes)
    output["task_count"] = 2
    output["task_identity_digest"] = _task_identity_digest(
        "enterpriseops/incident-1", "enterpriseops/incident-2"
    )
    conversion = receipt["conversion_index"]
    assert isinstance(conversion, dict)
    conversion["source_identity_count"] = 2
    conversion["task_identity_count"] = 2
    for kind in ("nop", "oracle"):
        summary = {
            "kind": kind,
            "status": "passed",
            "task_ids": ["enterpriseops/incident-1", "enterpriseops/incident-2"],
        }
        summary_bytes = _canonical_bytes(summary)
        (dataset_root / "evidence" / f"{kind}.json").write_bytes(summary_bytes)
        execution = receipt["execution_evidence"]
        assert isinstance(execution, dict)
        reference = execution[kind]
        assert isinstance(reference, dict)
        reference["digest"] = _digest(summary_bytes)
    definition = definition.model_copy(update={"task_count": 2})

    first_row = _conversion_index_row("incident-1")
    second_row = _conversion_index_row("incident-2")
    # The collision this test exists to prove is handled: same source id.
    first_row["source_task_id"] = "shared-source"
    second_row["source_task_id"] = "shared-source"
    manifest_rows = [
        {
            "source_task_id": "shared-source",
            "harbor_name": "enterpriseops/incident-1",
            "files": _task_manifest_files(
                dataset_root / "tasks" / "incident-1", "incident-1"
            ),
        },
        {
            "source_task_id": "shared-source",
            "harbor_name": "enterpriseops/incident-2",
            "files": _task_manifest_files(second_root, "incident-2"),
        },
    ]
    digests = _write_task_tree_manifest(tmp_path, manifest_rows)
    first_row["task_tree_manifest_digest"] = digests["enterpriseops/incident-1"]
    second_row["task_tree_manifest_digest"] = digests["enterpriseops/incident-2"]
    definition = _rewrite_conversion_index(
        tmp_path, definition, receipt, [first_row, second_row]
    )

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("full re-hash ran despite a declared manifest")

    monkeypatch.setattr(admission_module, "_directory_resources", forbidden)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    # This fixture is not a fully-passing receipt (identity/metadata gaps
    # unrelated to 254-D); what matters is that neither task's *tree*
    # verification failed despite sharing a source_task_id, and that the
    # forbidden full re-hash above was never reached to compensate.
    tree_failure_markers = (
        "manifest is unavailable",
        "manifest digest differs",
        "disagrees with its own tree digest",
        "changed since the receipt",
        "disagrees with the tree's files",
        "spot check failed",
    )
    assert not any(
        marker in finding.detail
        for finding in report.findings
        for marker in tree_failure_markers
    )


def test_full_validation_refuses_a_file_changed_since_the_receipt(
    tmp_path: Path,
) -> None:
    definition, task_root = _admit_with_task_tree_manifest(tmp_path)
    (task_root / "tests" / "test.sh").write_text(
        "#!/bin/sh\nexit 0\n# a harmless-looking extra line\n", encoding="utf-8"
    )

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert report.decision == "blocked"
    assert any(
        "changed since the receipt" in detail
        for detail in _details(report, "conversion_index:coverage_mismatch")
    )


def test_full_validation_refuses_an_undeclared_extra_file(tmp_path: Path) -> None:
    definition, task_root = _admit_with_task_tree_manifest(tmp_path)
    (task_root / "extra.txt").write_text("not in the manifest", encoding="utf-8")

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert report.decision == "blocked"
    assert any(
        "disagrees with the tree's files" in detail
        for detail in _details(report, "conversion_index:coverage_mismatch")
    )


def test_full_validation_refuses_a_manifest_that_disagrees_with_the_receipt(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    task_root = tmp_path / "enterpriseops" / "tasks" / "incident-1"
    row = _incident_1_manifest_row(task_root)
    _write_task_tree_manifest(tmp_path, [row])
    conversion_row = _conversion_index_row()
    # A digest that does not match the sidecar row actually on disk.
    conversion_row["task_tree_manifest_digest"] = "sha256:" + "0" * 64
    definition = _rewrite_conversion_index(
        tmp_path, definition, receipt, [conversion_row]
    )

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert report.decision == "blocked"
    assert any(
        "task tree manifest digest differs" in detail
        for detail in _details(report, "conversion_index:coverage_mismatch")
    )


def test_full_validation_falls_back_to_a_full_hash_when_no_manifest_is_declared(
    tmp_path: Path,
) -> None:
    """`_conversion_index_row` (unmodified) has no `task_tree_manifest_digest`.

    An older receipt must validate exactly as it did before 254-D.
    """
    definition, _ = _write_valid_catalog(tmp_path)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert report.decision == "pass"


def test_full_validation_spot_check_catches_a_declared_digest_stat_cannot_see(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only content, not stat, can catch a declared digest that lies.

    The manifest agrees with itself and with disk; only its bytes don't.
    """
    definition, receipt = _write_valid_catalog(tmp_path)
    task_root = tmp_path / "enterpriseops" / "tasks" / "incident-1"
    tampered_files = _incident_1_manifest_files(task_root)
    for entry in tampered_files:
        if entry["path"] == "tests/test.sh":
            entry["digest"] = "sha256:" + "1" * 64
    tampered_row: dict[str, object] = {
        "source_task_id": "incident-1",
        "harbor_name": "enterpriseops/incident-1",
        "files": tampered_files,
    }
    digests = _write_task_tree_manifest(tmp_path, [tampered_row])
    conversion_row = _conversion_index_row()
    conversion_row["task_tree_manifest_digest"] = digests["enterpriseops/incident-1"]
    # Recomputed from the same (tampered) per-file digests, so the manifest
    # is internally consistent -- the spot check is the only thing left.
    inventory: list[dict[str, object]] = sorted(
        ({"digest": e["digest"], "path": e["path"]} for e in tampered_files),
        key=lambda item: str(item["path"]),
    )
    conversion_row["task_tree_digest"] = _digest(_canonical_bytes(inventory))
    definition = _rewrite_conversion_index(
        tmp_path, definition, receipt, [conversion_row]
    )
    _settle_tree_clocks(monkeypatch, tampered_files)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert report.decision == "blocked"
    assert any(
        "spot check failed" in detail
        for detail in _details(report, "conversion_index:coverage_mismatch")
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


@pytest.mark.parametrize(
    "field,code",
    [
        ("category", "metadata:category_missing"),
        ("source_publication_date", "metadata:source_date_missing"),
    ],
)
def test_full_validation_requires_metadata_evidence_to_contain_declared_value(
    tmp_path: Path,
    field: str,
    code: str,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    metadata = receipt["product_metadata"]
    assert isinstance(metadata, dict)
    disposition = metadata[field]
    assert isinstance(disposition, dict)
    disposition["value"] = "declared-value-absent-from-evidence"
    definition = _rewrite_receipt(tmp_path, definition, receipt)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert code in _codes(report)


@pytest.mark.parametrize(
    "source_date",
    [
        "2025-4-01",
        "2025-02-30",
        "20250401",
        "2025-W14-2",
        "2025-04-01T00:00:00Z",
    ],
)
def test_full_validation_rejects_non_calendar_source_publication_dates(
    tmp_path: Path,
    source_date: str,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    source_row = _source_jsonl_row()
    source_row["source_publication_date"] = source_date
    evidence_bytes = _canonical_bytes(source_row)
    (tmp_path / "enterpriseops" / "source" / "tasks.jsonl").write_bytes(evidence_bytes)
    source_inventory = receipt["source_inventory"]
    assert isinstance(source_inventory, dict)
    artifacts = source_inventory["artifacts"]
    assert isinstance(artifacts, list)
    artifact = artifacts[0]
    assert isinstance(artifact, dict)
    artifact["digest"] = _digest(evidence_bytes)
    artifact["size_bytes"] = len(evidence_bytes)
    metadata = receipt["product_metadata"]
    assert isinstance(metadata, dict)
    category_metadata = metadata["category"]
    assert isinstance(category_metadata, dict)
    category_metadata["evidence_digest"] = _digest(evidence_bytes)
    source_date_metadata = metadata["source_publication_date"]
    assert isinstance(source_date_metadata, dict)
    source_date_metadata.update(
        {
            "evidence_digest": _digest(evidence_bytes),
            "value": source_date,
        }
    )
    conversion_row = _conversion_index_row()
    conversion_row["source_values_digest"] = _digest(
        _canonical_source_bytes(source_row)
    )
    definition = _rewrite_conversion_index(
        tmp_path, definition, receipt, [conversion_row]
    )

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert "metadata:source_date_missing" in _codes(report)


def test_full_validation_preserves_source_publication_date_waiver(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    metadata = receipt["product_metadata"]
    assert isinstance(metadata, dict)
    metadata["source_publication_date"] = {
        "kind": "waiver",
        "reason": "Upstream source does not publish a creation date.",
    }
    definition = _rewrite_receipt(tmp_path, definition, receipt)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert report.decision == "pass"
    assert report.product_metadata is not None
    assert report.product_metadata.source_publication_date is None


def test_full_validation_requires_metadata_evidence_digest_match(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    metadata = receipt["product_metadata"]
    assert isinstance(metadata, dict)
    category = metadata["category"]
    assert isinstance(category, dict)
    category["evidence_digest"] = "sha256:" + "0" * 64
    definition = _rewrite_receipt(tmp_path, definition, receipt)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert "metadata:category_missing" in _codes(report)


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


def _with_real_agent_runs(
    tmp_path: Path, definition, receipt: dict[str, object], *, runs: int, timeout
):
    if timeout is not None:
        definition = _rewrite_task_toml(
            tmp_path,
            definition,
            receipt,
            _task_toml() + f"\n[agent]\ntimeout_sec = {timeout}\n".encode(),
        )
    evidence = receipt["execution_evidence"]
    assert isinstance(evidence, dict)
    references = evidence["real_agents"]
    assert isinstance(references, list)
    evidence["real_agents"] = references[:runs]
    return _rewrite_receipt(tmp_path, definition, receipt)


@pytest.mark.parametrize(
    "timeout,runs,admitted",
    [
        (28800, 1, True),
        (28800.0, 2, True),
        (86400, 1, True),
        (28799.9, 1, False),
        (28799.9, 2, False),
        (None, 1, False),
        (28800, 0, False),
        (28800, 3, True),
        (10**400, 1, True),
        (28799.9, 3, True),
    ],
)
def test_full_validation_admits_long_horizon_datasets_with_fewer_real_runs(
    tmp_path: Path, timeout: float | None, runs: int, admitted: bool
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    definition = _with_real_agent_runs(
        tmp_path, definition, receipt, runs=runs, timeout=timeout
    )

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert (
        "execution_evidence:real_agent_incomplete" not in _codes(report)
    ) is admitted
    long_horizon = runs > 0 and timeout is not None and timeout >= 28800
    assert report.long_horizon_real_runs == (runs if long_horizon else None)
    assert (b"long_horizon_real_runs" in report.report_bytes) is long_horizon


def test_long_horizon_report_round_trips_through_the_persisted_document(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    definition = _with_real_agent_runs(
        tmp_path, definition, receipt, runs=1, timeout=28800
    )
    report = validate_dataset_admission(tmp_path, definition, mode="full")
    assert report.decision == "pass"

    restored = admission_report_from_document(json.loads(report.report_bytes))

    assert restored.long_horizon_real_runs == 1
    assert restored.report_bytes == report.report_bytes
    with pytest.raises(AdmissionReportCorrupt):
        admission_report_from_document(
            {**json.loads(report.report_bytes), "long_horizon_real_runs": "1"}
        )


def test_long_horizon_single_run_still_needs_every_declared_subtype(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    output = receipt["output_inventory"]
    assert isinstance(output, dict)
    output["environment_subtypes"] = ["browser", "terminal"]
    definition = _with_real_agent_runs(
        tmp_path, definition, receipt, runs=1, timeout=28800
    )

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert "execution_evidence:real_agent_incomplete" in _codes(report)


def test_a_blocked_long_horizon_report_does_not_claim_the_rule_admitted_it(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    output = receipt["output_inventory"]
    assert isinstance(output, dict)
    output["environment_subtypes"] = ["browser", "terminal"]
    definition = _with_real_agent_runs(
        tmp_path, definition, receipt, runs=1, timeout=28800
    )

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert report.decision == "blocked"
    assert report.long_horizon_real_runs is None
    assert b"long_horizon_real_runs" not in report.report_bytes


def test_a_long_horizon_report_blocked_by_a_later_validator_records_no_run_count(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    definition = _with_real_agent_runs(
        tmp_path, definition, receipt, runs=1, timeout=28800
    )
    (tmp_path / "enterpriseops" / "LICENSE").write_text("x", encoding="utf-8")
    receipt["license_evidence"] = [
        {"path": "enterpriseops/LICENSE", "digest": "sha256:" + "0" * 64}
    ]
    definition = _rewrite_receipt(tmp_path, definition, receipt)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert _codes(report) == ["license_evidence:digest_mismatch"]
    assert report.long_horizon_real_runs is None
    assert b"long_horizon_real_runs" not in report.report_bytes


@pytest.mark.parametrize(
    "decision,runs", [("blocked", 1), ("pass", 0), ("pass", True), ("pass", 11)]
)
def test_the_long_horizon_run_count_is_a_positive_count_on_a_passing_report(
    decision: str, runs: int
) -> None:
    findings = () if decision == "pass" else (AdmissionFinding(code="x:y", detail="d"),)
    with pytest.raises(ValueError):
        build_admission_report(
            decision=decision,  # type: ignore[arg-type]
            receipt_path=None,
            receipt_digest=None,
            findings=findings,
            long_horizon_real_runs=runs,
        )


def test_long_horizon_reads_the_timeout_output_validation_saw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    definition = _with_real_agent_runs(
        tmp_path, definition, receipt, runs=1, timeout=60
    )
    task_toml = tmp_path / "enterpriseops" / "tasks" / "incident-1" / "task.toml"
    validate_output = admission_module._validate_output_inventory

    def validate_then_swap(context):
        findings = validate_output(context)
        task_toml.write_bytes(_task_toml() + b"\n[agent]\ntimeout_sec = 28800\n")
        return findings

    monkeypatch.setattr(
        admission_module, "_validate_output_inventory", validate_then_swap
    )

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert "execution_evidence:real_agent_incomplete" in _codes(report)
    assert report.long_horizon_real_runs is None


def test_long_horizon_single_run_still_needs_gate_coverage(tmp_path: Path) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    definition = _with_real_agent_runs(
        tmp_path, definition, receipt, runs=1, timeout=28800
    )
    nop = _nop_summary()
    nop["task_ids"] = []
    nop_bytes = _canonical_bytes(nop)
    (tmp_path / "enterpriseops" / "evidence" / "nop.json").write_bytes(nop_bytes)
    execution = receipt["execution_evidence"]
    assert isinstance(execution, dict)
    nop_reference = execution["nop"]
    assert isinstance(nop_reference, dict)
    nop_reference["digest"] = _digest(nop_bytes)
    definition = _rewrite_receipt(tmp_path, definition, receipt)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert "execution_evidence:nop_incomplete" in _codes(report)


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


def test_full_validation_rejects_task_index_subtype_outside_declared_set(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    task_index_path = tmp_path / "enterpriseops" / "task-index.json"
    rows = json.loads(task_index_path.read_bytes())
    assert isinstance(rows, list)
    row = rows[0]
    assert isinstance(row, dict)
    row["environment_subtype"] = "terminal"
    task_index_bytes = _canonical_bytes(rows)
    task_index_path.write_bytes(task_index_bytes)
    output = receipt["output_inventory"]
    assert isinstance(output, dict)
    output["task_index_digest"] = _digest(task_index_bytes)
    definition = _rewrite_receipt(tmp_path, definition, receipt)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert "output_inventory:task_count_mismatch" in _codes(report)


@pytest.mark.parametrize(
    ("task_toml", "declared_mode"),
    [
        (_task_toml(mode="shared"), "separate"),
        (
            b'name = "incident-1"\n\n[verifier.environment]\ntype = "local"\n',
            "shared",
        ),
        (b'name = "incident-1"\n', "separate"),
    ],
    ids=["explicit-shared", "implicit-separate", "implicit-shared"],
)
def test_full_validation_rejects_verifier_mode_mismatch(
    tmp_path: Path, task_toml: bytes, declared_mode: str
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    output = receipt["output_inventory"]
    assert isinstance(output, dict)
    output["verifier_modes"] = [declared_mode]
    definition = _rewrite_task_toml(tmp_path, definition, receipt, task_toml)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert any(
        "verifier mode set differs" in detail
        for detail in _details(report, "output_inventory:task_count_mismatch")
    )


def test_full_validation_rejects_duplicate_verifier_mode_declarations(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    output = receipt["output_inventory"]
    assert isinstance(output, dict)
    output["verifier_modes"] = ["separate", "separate"]
    definition = _rewrite_receipt(tmp_path, definition, receipt)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert any(
        "verifier mode set differs" in detail
        for detail in _details(report, "output_inventory:task_count_mismatch")
    )


def test_full_validation_rejects_valid_diagnostic_subtype_outside_declared_set(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    summary = _real_agent_summaries()[0]
    summary["environment_subtype"] = "terminal"
    summary_bytes = _canonical_bytes(summary)
    (tmp_path / "enterpriseops" / "evidence" / "agent-a.json").write_bytes(
        summary_bytes
    )
    execution = receipt["execution_evidence"]
    assert isinstance(execution, dict)
    references = execution["real_agents"]
    assert isinstance(references, list)
    reference = references[0]
    assert isinstance(reference, dict)
    reference["digest"] = _digest(summary_bytes)
    reference["environment_subtype"] = "terminal"
    definition = _rewrite_receipt(tmp_path, definition, receipt)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert "execution_evidence:real_agent_incomplete" in _codes(report)


def test_full_validation_requires_metadata_evidence_from_source_inventory(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    metadata = receipt["product_metadata"]
    assert isinstance(metadata, dict)
    category = metadata["category"]
    assert isinstance(category, dict)
    category["evidence_path"] = "enterpriseops/README.md"
    definition = _rewrite_receipt(tmp_path, definition, receipt)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert "metadata:category_missing" in _codes(report)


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


def test_full_validation_accepts_digest_pinned_nop_exception_evidence(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    task_id = "enterpriseops/incident-1"
    policy = {
        "exception_type": "RewardFileNotFoundError",
        "scope": "listed_tasks",
        "task_ids": [task_id],
    }
    nop = {
        "allowed_exception": policy,
        "kind": "nop",
        "scope": "sampled",
        "status": "passed",
        "task_ids": [task_id],
        "trials": [
            {
                "answer_bytes": 0,
                "exception_type": "RewardFileNotFoundError",
                "outcome": "expected_exception",
                "reward_present": False,
                "task_id": task_id,
            }
        ],
    }
    nop_bytes = _canonical_bytes(nop)
    (tmp_path / "enterpriseops/evidence/nop.json").write_bytes(nop_bytes)
    execution = receipt["execution_evidence"]
    assert isinstance(execution, dict)
    reference = execution["nop"]
    assert isinstance(reference, dict)
    reference["allowed_exception"] = policy
    reference["digest"] = _digest(nop_bytes)
    definition = _rewrite_receipt(tmp_path, definition, receipt)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert report.decision == "pass"
    assert report.findings == ()


def test_full_validation_accepts_digest_pinned_derivation_oracle_calibration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    task_id = "enterpriseops/incident-1"
    calibration = {
        "controls": [{"expected_reward": 0.75, "task_id": task_id}],
        "kind": "derivation_only_semantic_oracle",
        "scope": "listed_tasks",
    }
    oracle = {
        "calibration": calibration,
        "kind": "oracle",
        "scope": "sampled",
        "status": "calibrated",
        "task_ids": [task_id],
        "trials": [{"exceptions": 0, "reward": 0.75, "task_id": task_id}],
    }
    oracle_bytes = _canonical_bytes(oracle)
    (tmp_path / "enterpriseops/evidence/oracle.json").write_bytes(oracle_bytes)
    execution = receipt["execution_evidence"]
    assert isinstance(execution, dict)
    reference = execution["oracle"]
    assert isinstance(reference, dict)
    reference["calibration"] = calibration
    reference["digest"] = _digest(oracle_bytes)
    definition = _rewrite_receipt(tmp_path, definition, receipt)
    monkeypatch.setitem(
        admission_module._APPROVED_ORACLE_CALIBRATIONS,
        (definition.source_id, definition.source_revision),
        admission_module._OracleCalibrationApproval(
            catalog_dataset_id=definition.catalog_dataset_id,
            manifest_digest=str(receipt["output_inventory"]["manifest_digest"]),
            source_artifact_digests=frozenset(
                artifact["digest"]
                for artifact in receipt["source_inventory"]["artifacts"]
            ),
            task_identity_count=1,
            task_identity_digest=_task_identity_digest(task_id),
            task_tree_set_digest=admission_module._task_tree_set_digest(
                {task_id: str(_conversion_index_row()["task_tree_digest"])}
            ),
            conversion_mapping_digest=_conversion_mapping_digest(
                _conversion_index_row()
            ),
            controls=((task_id, 0.75, _conversion_index_row()["task_tree_digest"]),),
        ),
    )

    report = validate_dataset_admission(tmp_path, definition, mode="calibration")

    assert report.decision == "pass"
    assert report.findings == ()
    assert report.approved_oracle_calibration is True

    monkeypatch.delitem(
        admission_module._APPROVED_ORACLE_CALIBRATIONS,
        (definition.source_id, definition.source_revision),
    )
    unapproved = validate_dataset_admission(tmp_path, definition, mode="calibration")

    assert "oracle_calibration:approval_mismatch" in _codes(unapproved)
    assert unapproved.approved_oracle_calibration is False


def test_full_validation_rejects_calibration_when_an_unapproved_task_is_added(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    task_id = "enterpriseops/incident-1"
    calibration = {
        "controls": [{"expected_reward": 0.75, "task_id": task_id}],
        "kind": "derivation_only_semantic_oracle",
        "scope": "listed_tasks",
    }
    oracle = {
        "calibration": calibration,
        "kind": "oracle",
        "scope": "sampled",
        "status": "calibrated",
        "task_ids": [task_id],
        "trials": [{"exceptions": 0, "reward": 0.75, "task_id": task_id}],
    }
    oracle_bytes = _canonical_bytes(oracle)
    (tmp_path / "enterpriseops/evidence/oracle.json").write_bytes(oracle_bytes)
    execution = receipt["execution_evidence"]
    assert isinstance(execution, dict)
    reference = execution["oracle"]
    assert isinstance(reference, dict)
    reference["calibration"] = calibration
    reference["digest"] = _digest(oracle_bytes)
    definition = _add_task_from_existing_source(
        tmp_path, definition, receipt, "incident-2"
    )
    monkeypatch.setitem(
        admission_module._APPROVED_ORACLE_CALIBRATIONS,
        (definition.source_id, definition.source_revision),
        admission_module._OracleCalibrationApproval(
            catalog_dataset_id=definition.catalog_dataset_id,
            manifest_digest=str(receipt["output_inventory"]["manifest_digest"]),
            source_artifact_digests=frozenset(
                artifact["digest"]
                for artifact in receipt["source_inventory"]["artifacts"]
            ),
            task_identity_count=1,
            task_identity_digest=_task_identity_digest(task_id),
            task_tree_set_digest=admission_module._task_tree_set_digest(
                {task_id: str(_conversion_index_row()["task_tree_digest"])}
            ),
            conversion_mapping_digest=_conversion_mapping_digest(
                _conversion_index_row()
            ),
            controls=((task_id, 0.75, _conversion_index_row()["task_tree_digest"]),),
        ),
    )

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert "oracle_calibration:approval_mismatch" in _codes(report)
    assert "execution_evidence:oracle_incomplete" not in _codes(report)


def test_rli_oracle_calibration_approval_is_bound_to_reviewed_content() -> None:
    approval = admission_module._APPROVED_ORACLE_CALIBRATIONS[
        (
            "cais/rli-public-set",
            "9082f6552f35a12b4c792959d8352d092de35404",
        )
    ]

    assert approval == admission_module._OracleCalibrationApproval(
        catalog_dataset_id="rli/rli",
        manifest_digest=(
            "sha256:847a48885754c39bb0ff2df56d01bff1ffb1f8c79315d11ea093a34568509b8e"
        ),
        source_artifact_digests=frozenset(
            {"sha256:13bbc93931229ab33ea6142a4f05b117daf72c796c4b331c89210f2bb3ec2a28"}
        ),
        task_identity_count=10,
        task_identity_digest=(
            "sha256:dd334e23c62fa0f787afff866a022a4f22bc5331e755f460eb8ea0df3ad3b64b"
        ),
        task_tree_set_digest=(
            "sha256:45591c3655e79217182ac2b9749612da42ad031465c5b61310fde744809456d7"
        ),
        conversion_mapping_digest=(
            "sha256:0905900e20e93824ebaab02208efda3c6023a2ca9b9129dc633a5c73d2e95886"
        ),
        controls=(
            (
                "rli/apartment-interior-design-006",
                0.909091,
                "sha256:a78f0ed157b823f1bca9b3f5bf85f7680e67604e26b862613a4d50cb4c5deb75",
            ),
        ),
    )


@pytest.mark.parametrize(
    "approval_mismatch",
    [
        "source_digest",
        "catalog_dataset_id",
        "manifest_digest",
        "task_identity_count",
        "task_identity_digest",
        "conversion_mapping_digest",
        "task_tree_digest",
        "task_tree_set_digest",
    ],
)
def test_full_validation_rejects_calibration_for_untrusted_content(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    approval_mismatch: str,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    task_id = "enterpriseops/incident-1"
    calibration = {
        "controls": [{"expected_reward": 0.75, "task_id": task_id}],
        "kind": "derivation_only_semantic_oracle",
        "scope": "listed_tasks",
    }
    oracle = {
        "calibration": calibration,
        "kind": "oracle",
        "scope": "sampled",
        "status": "calibrated",
        "task_ids": [task_id],
        "trials": [{"exceptions": 0, "reward": 0.75, "task_id": task_id}],
    }
    oracle_bytes = _canonical_bytes(oracle)
    (tmp_path / "enterpriseops/evidence/oracle.json").write_bytes(oracle_bytes)
    execution = receipt["execution_evidence"]
    assert isinstance(execution, dict)
    reference = execution["oracle"]
    assert isinstance(reference, dict)
    reference["calibration"] = calibration
    reference["digest"] = _digest(oracle_bytes)
    definition = _rewrite_receipt(tmp_path, definition, receipt)
    source_inventory = receipt["source_inventory"]
    assert isinstance(source_inventory, dict)
    artifacts = source_inventory["artifacts"]
    assert isinstance(artifacts, list)
    source_digests = frozenset(
        str(artifact["digest"]) for artifact in artifacts if isinstance(artifact, dict)
    )
    task_tree_digest = str(_conversion_index_row()["task_tree_digest"])
    task_identity_count = 1
    task_identity_digest = _task_identity_digest(task_id)
    task_tree_set_digest = admission_module._task_tree_set_digest(
        {task_id: task_tree_digest}
    )
    conversion_mapping_digest = _conversion_mapping_digest(_conversion_index_row())
    catalog_dataset_id = definition.catalog_dataset_id
    manifest_digest = str(receipt["output_inventory"]["manifest_digest"])
    if approval_mismatch == "source_digest":
        source_digests = frozenset({"sha256:" + "0" * 64})
    elif approval_mismatch == "catalog_dataset_id":
        catalog_dataset_id = "other/dataset"
    elif approval_mismatch == "manifest_digest":
        manifest_digest = "sha256:" + "0" * 64
    elif approval_mismatch == "task_identity_count":
        task_identity_count = 2
    elif approval_mismatch == "task_identity_digest":
        task_identity_digest = "sha256:" + "0" * 64
    elif approval_mismatch == "conversion_mapping_digest":
        conversion_mapping_digest = "sha256:" + "0" * 64
    elif approval_mismatch == "task_tree_digest":
        task_tree_digest = "sha256:" + "0" * 64
    else:
        task_tree_set_digest = "sha256:" + "0" * 64
    monkeypatch.setitem(
        admission_module._APPROVED_ORACLE_CALIBRATIONS,
        (definition.source_id, definition.source_revision),
        admission_module._OracleCalibrationApproval(
            catalog_dataset_id=catalog_dataset_id,
            manifest_digest=manifest_digest,
            source_artifact_digests=source_digests,
            task_identity_count=task_identity_count,
            task_identity_digest=task_identity_digest,
            task_tree_set_digest=task_tree_set_digest,
            conversion_mapping_digest=conversion_mapping_digest,
            controls=((task_id, 0.75, task_tree_digest),),
        ),
    )

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert "oracle_calibration:approval_mismatch" in _codes(report)
    assert "execution_evidence:oracle_incomplete" not in _codes(report)


@pytest.mark.parametrize(
    ("renamed_dataset_id", "renamed_version"),
    [
        ("trusted-looking/renamed", "1.0.0"),
        ("enterpriseops/enterpriseops", "9.9.9"),
    ],
)
def test_full_validation_rejects_calibration_when_publication_identity_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    renamed_dataset_id: str,
    renamed_version: str,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    task_id = "enterpriseops/incident-1"
    calibration = {
        "controls": [{"expected_reward": 0.75, "task_id": task_id}],
        "kind": "derivation_only_semantic_oracle",
        "scope": "listed_tasks",
    }
    oracle = {
        "calibration": calibration,
        "kind": "oracle",
        "scope": "sampled",
        "status": "calibrated",
        "task_ids": [task_id],
        "trials": [{"exceptions": 0, "reward": 0.75, "task_id": task_id}],
    }
    oracle_bytes = _canonical_bytes(oracle)
    (tmp_path / "enterpriseops/evidence/oracle.json").write_bytes(oracle_bytes)
    execution = receipt["execution_evidence"]
    assert isinstance(execution, dict)
    reference = execution["oracle"]
    assert isinstance(reference, dict)
    reference["calibration"] = calibration
    reference["digest"] = _digest(oracle_bytes)

    output = receipt["output_inventory"]
    identity = receipt["identity"]
    assert isinstance(output, dict)
    assert isinstance(identity, dict)
    approved_manifest_digest = str(output["manifest_digest"])
    approved_dataset_id = definition.catalog_dataset_id
    monkeypatch.setitem(
        admission_module._APPROVED_ORACLE_CALIBRATIONS,
        (definition.source_id, definition.source_revision),
        admission_module._OracleCalibrationApproval(
            catalog_dataset_id=approved_dataset_id,
            manifest_digest=approved_manifest_digest,
            source_artifact_digests=frozenset(
                artifact["digest"]
                for artifact in receipt["source_inventory"]["artifacts"]
            ),
            task_identity_count=1,
            task_identity_digest=_task_identity_digest(task_id),
            task_tree_set_digest=admission_module._task_tree_set_digest(
                {task_id: str(_conversion_index_row()["task_tree_digest"])}
            ),
            conversion_mapping_digest=_conversion_mapping_digest(
                _conversion_index_row()
            ),
            controls=((task_id, 0.75, _conversion_index_row()["task_tree_digest"]),),
        ),
    )

    manifest_bytes = (
        _manifest_bytes("incident-1")
        .replace(
            b'name = "enterpriseops/enterpriseops"',
            f'name = "{renamed_dataset_id}"'.encode(),
        )
        .replace(b'version = "1.0.0"', f'version = "{renamed_version}"'.encode())
    )
    (tmp_path / "enterpriseops/tasks/dataset.toml").write_bytes(manifest_bytes)
    output["manifest_digest"] = _digest(manifest_bytes)
    identity["catalog_dataset_id"] = renamed_dataset_id
    definition = definition.model_copy(
        update={"catalog_dataset_id": renamed_dataset_id}
    )
    definition = _rewrite_receipt(tmp_path, definition, receipt)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert "oracle_calibration:approval_mismatch" in _codes(report)
    assert report.approved_oracle_calibration is False


def test_conversion_mapping_digest_binds_each_source_to_its_task() -> None:
    original = [
        _conversion_index_row("incident-1"),
        _conversion_index_row("incident-2"),
    ]
    permuted = copy.deepcopy(original)
    source_fields = (
        "source_artifact",
        "source_identity",
        "source_task_id",
        "source_values_digest",
    )
    for field in source_fields:
        permuted[0][field], permuted[1][field] = (
            permuted[1][field],
            permuted[0][field],
        )

    assert {
        str(row["harbor_name"]): str(row["task_tree_digest"]) for row in original
    } == {str(row["harbor_name"]): str(row["task_tree_digest"]) for row in permuted}
    assert _conversion_mapping_digest(*original) != _conversion_mapping_digest(
        *permuted
    )


# --- sampled gate evidence: 3 nop + 3 oracle + 3 real trials on the SAME tasks ---
from ge_api.services.dataset_admission import (  # noqa: E402
    _gate_document_complete,
    _oracle_document_complete,
)


def _gate_doc(
    kind: str, task_ids: list[str], status: str = "passed", **extra: object
) -> dict[str, object]:
    return {"kind": kind, "status": status, "task_ids": task_ids, **extra}


def test_sampled_gate_evidence_covering_the_real_agent_tasks_is_complete() -> None:
    inventory = {f"ds/t{i}" for i in range(1, 101)}
    real = {"ds/t3", "ds/t41", "ds/t77"}
    doc = _gate_doc("nop", ["ds/t3", "ds/t41", "ds/t77"], scope="sampled")
    assert _gate_document_complete(doc, "nop", inventory, real)


def test_full_corpus_gate_evidence_is_still_complete() -> None:
    inventory = {"ds/t1", "ds/t2", "ds/t3"}
    doc = _gate_doc("oracle", sorted(inventory), scope="full")
    assert _gate_document_complete(doc, "oracle", inventory, {"ds/t2"})


def _expected_exception_nop_doc(
    *,
    task_ids: list[str] | None = None,
    exception_type: str = "RewardFileNotFoundError",
) -> dict[str, object]:
    scoped_tasks = task_ids or ["ds/t1", "ds/t2"]
    return _gate_doc(
        "nop",
        scoped_tasks,
        scope="sampled",
        allowed_exception={
            "exception_type": exception_type,
            "scope": "listed_tasks",
            "task_ids": scoped_tasks,
        },
        trials=[
            {
                "answer_bytes": 0,
                "exception_type": exception_type,
                "outcome": "expected_exception",
                "reward_present": False,
                "task_id": task_id,
            }
            for task_id in scoped_tasks
        ],
    )


def _expected_exception_policy(
    document: dict[str, object],
) -> AllowedNopExceptionPolicy:
    return AllowedNopExceptionPolicy.model_validate_json(
        json.dumps(document["allowed_exception"])
    )


def test_nop_expected_exception_policy_is_complete_when_every_trial_matches() -> None:
    document = _expected_exception_nop_doc()
    policy = _expected_exception_policy(document)

    assert _gate_document_complete(
        document,
        "nop",
        {"ds/t1", "ds/t2", "ds/t3"},
        {"ds/t1", "ds/t2"},
        allowed_exception=policy,
    )


@pytest.mark.parametrize(
    ("mutation", "value"),
    [
        ("wrong_exception", "VerifierCrashed"),
        ("wrong_outcome", "failed"),
        ("nonempty_answer", 12),
        ("unexpected_reward", True),
        ("missing_trial", None),
        ("task_outside_scope", "ds/t3"),
    ],
)
def test_nop_expected_exception_policy_fails_closed_on_mismatch(
    mutation: str, value: object
) -> None:
    document = _expected_exception_nop_doc()
    policy = _expected_exception_policy(document)
    trials = document["trials"]
    assert isinstance(trials, list)
    first = trials[0]
    assert isinstance(first, dict)
    if mutation == "wrong_exception":
        first["exception_type"] = value
    elif mutation == "wrong_outcome":
        first["outcome"] = value
    elif mutation == "nonempty_answer":
        first["answer_bytes"] = value
    elif mutation == "unexpected_reward":
        first["reward_present"] = value
    elif mutation == "missing_trial":
        trials.pop()
    elif mutation == "task_outside_scope":
        first["task_id"] = value

    assert not _gate_document_complete(
        document,
        "nop",
        {"ds/t1", "ds/t2", "ds/t3"},
        {"ds/t1", "ds/t2"},
        allowed_exception=policy,
    )


def test_oracle_cannot_declare_an_allowed_exception_policy() -> None:
    document = _expected_exception_nop_doc()
    document["kind"] = "oracle"
    policy = _expected_exception_policy(document)

    assert not _gate_document_complete(
        document,
        "oracle",
        {"ds/t1", "ds/t2"},
        {"ds/t1", "ds/t2"},
        allowed_exception=policy,
    )


def test_nop_exception_evidence_requires_an_explicit_receipt_policy() -> None:
    document = _expected_exception_nop_doc(task_ids=["ds/t1"])

    assert not _gate_document_complete(
        document,
        "nop",
        {"ds/t1"},
        {"ds/t1"},
    )


def test_nop_exception_trials_require_explicit_evidence_and_receipt_policy() -> None:
    document = _expected_exception_nop_doc(task_ids=["ds/t1"])
    document.pop("allowed_exception")

    assert not _gate_document_complete(
        document,
        "nop",
        {"ds/t1"},
        {"ds/t1"},
    )


def _derivation_oracle_doc(
    *,
    task_rewards: list[tuple[str, float]] | None = None,
) -> dict[str, object]:
    values = task_rewards or [("ds/t1", 0.75), ("ds/t2", 0.625)]
    calibration = {
        "controls": [
            {"expected_reward": reward, "task_id": task_id}
            for task_id, reward in values
        ],
        "kind": "derivation_only_semantic_oracle",
        "scope": "listed_tasks",
    }
    return _gate_doc(
        "oracle",
        [task_id for task_id, _ in values],
        status="calibrated",
        scope="sampled",
        calibration=calibration,
        trials=[
            {"exceptions": 0, "reward": reward, "task_id": task_id}
            for task_id, reward in values
        ],
    )


def _derivation_oracle_policy(
    document: dict[str, object],
) -> OracleCalibrationPolicy:
    return OracleCalibrationPolicy.model_validate_json(
        json.dumps(document["calibration"])
    )


def test_derivation_oracle_is_complete_when_every_control_matches() -> None:
    document = _derivation_oracle_doc()
    policy = _derivation_oracle_policy(document)

    assert _oracle_document_complete(
        document,
        {"ds/t1", "ds/t2", "ds/t3"},
        {"ds/t1", "ds/t2"},
        calibration=policy,
    )


def _mixed_oracle_doc() -> tuple[dict[str, object], OracleCalibrationPolicy]:
    document = _derivation_oracle_doc(task_rewards=[("ds/t1", 0.75)])
    task_ids = document["task_ids"]
    trials = document["trials"]
    assert isinstance(task_ids, list)
    assert isinstance(trials, list)
    task_ids.extend(["ds/t2", "ds/t3"])
    trials.extend(
        [
            {"exceptions": 0, "reward": 1.0, "task_id": "ds/t2"},
            {"exceptions": 0, "reward": 1.0, "task_id": "ds/t3"},
        ]
    )
    return document, _derivation_oracle_policy(document)


def test_calibrated_oracle_may_include_ordinary_perfect_controls() -> None:
    document, policy = _mixed_oracle_doc()

    assert _oracle_document_complete(
        document,
        {"ds/t1", "ds/t2", "ds/t3", "ds/t4"},
        {"ds/t1", "ds/t2", "ds/t3"},
        calibration=policy,
    )


@pytest.mark.parametrize(
    "mutation",
    [
        "unapproved_subperfect_task",
        "missing_ordinary_trial",
        "ordinary_reward_drift",
        "real_coverage_outside_union",
    ],
)
def test_mixed_calibrated_oracle_fails_closed(mutation: str) -> None:
    document, policy = _mixed_oracle_doc()
    trials = document["trials"]
    assert isinstance(trials, list)
    ordinary = trials[1]
    assert isinstance(ordinary, dict)
    covered = {"ds/t1", "ds/t2", "ds/t3"}
    if mutation == "unapproved_subperfect_task":
        ordinary["reward"] = 0.9
    elif mutation == "missing_ordinary_trial":
        trials.pop()
    elif mutation == "ordinary_reward_drift":
        ordinary["reward"] = 0.999999
    elif mutation == "real_coverage_outside_union":
        covered.add("ds/t4")

    assert not _oracle_document_complete(
        document,
        {"ds/t1", "ds/t2", "ds/t3", "ds/t4"},
        covered,
        calibration=policy,
    )


@pytest.mark.parametrize(
    ("mutation", "value"),
    [
        ("wrong_status", "passed"),
        ("wrong_kind", "nop"),
        ("wrong_reward", 0.74),
        ("policy_mismatch", 0.74),
        ("exception", 1),
        ("missing_trial", None),
        ("outside_task", "ds/t3"),
        ("extra_trial_field", "unexpected"),
    ],
)
def test_derivation_oracle_calibration_fails_closed_on_mismatch(
    mutation: str, value: object
) -> None:
    document = _derivation_oracle_doc()
    policy = _derivation_oracle_policy(document)
    trials = document["trials"]
    assert isinstance(trials, list)
    first = trials[0]
    assert isinstance(first, dict)
    if mutation == "wrong_status":
        document["status"] = value
    elif mutation == "wrong_kind":
        document["kind"] = value
    elif mutation == "wrong_reward":
        first["reward"] = value
    elif mutation == "policy_mismatch":
        calibration = document["calibration"]
        assert isinstance(calibration, dict)
        controls = calibration["controls"]
        assert isinstance(controls, list)
        control = controls[0]
        assert isinstance(control, dict)
        control["expected_reward"] = value
    elif mutation == "exception":
        first["exceptions"] = value
    elif mutation == "missing_trial":
        trials.pop()
    elif mutation == "outside_task":
        first["task_id"] = value
    elif mutation == "extra_trial_field":
        first["detail"] = value

    assert not _oracle_document_complete(
        document,
        {"ds/t1", "ds/t2", "ds/t3"},
        {"ds/t1", "ds/t2"},
        calibration=policy,
    )


def test_derivation_oracle_evidence_requires_an_explicit_receipt_policy() -> None:
    document = _derivation_oracle_doc(task_rewards=[("ds/t1", 0.75)])

    assert not _oracle_document_complete(
        document,
        {"ds/t1"},
        {"ds/t1"},
    )


def test_ordinary_oracle_rejects_undeclared_calibration_fields() -> None:
    document = _derivation_oracle_doc(task_rewards=[("ds/t1", 0.75)])
    document["status"] = "passed"

    assert not _oracle_document_complete(
        document,
        {"ds/t1"},
        {"ds/t1"},
    )


@pytest.mark.parametrize("expected_reward", [0.0, 1.0, -0.1, 1.1, float("nan")])
def test_derivation_oracle_policy_requires_a_finite_sub_one_reward(
    expected_reward: float,
) -> None:
    document = _derivation_oracle_doc(task_rewards=[("ds/t1", expected_reward)])

    with pytest.raises(ValueError):
        _derivation_oracle_policy(document)


def test_derivation_oracle_policy_requires_unique_control_tasks() -> None:
    document = _derivation_oracle_doc(task_rewards=[("ds/t1", 0.75), ("ds/t1", 0.625)])

    with pytest.raises(ValueError):
        _derivation_oracle_policy(document)


def test_nop_reference_cannot_declare_an_oracle_calibration() -> None:
    receipt = _receipt()
    execution = receipt["execution_evidence"]
    assert isinstance(execution, dict)
    nop = execution["nop"]
    assert isinstance(nop, dict)
    nop["calibration"] = _derivation_oracle_doc()["calibration"]

    with pytest.raises(ValueError):
        _validate(receipt)


def test_gate_evidence_missing_a_real_agent_task_is_incomplete() -> None:
    inventory = {"ds/t1", "ds/t2", "ds/t3", "ds/t4"}
    doc = _gate_doc("nop", ["ds/t1", "ds/t2"])
    assert not _gate_document_complete(doc, "nop", inventory, {"ds/t1", "ds/t3"})


@pytest.mark.parametrize(
    "doc",
    [
        _gate_doc("nop", []),
        _gate_doc("nop", ["ds/t1"], status="incomplete"),
        _gate_doc("nop", ["ds/t1"], status="failed"),
        _gate_doc("oracle", ["ds/t1"]),
        _gate_doc("nop", ["ds/t1", "ds/t1"]),
        _gate_doc("nop", ["outside"]),
    ],
)
def test_gate_evidence_shape_failures_are_incomplete(doc: dict[str, object]) -> None:
    assert not _gate_document_complete(doc, "nop", {"ds/t1", "ds/t2"}, {"ds/t1"})


def test_admission_report_from_document_treats_a_nan_as_corrupt() -> None:
    document = json.loads(
        '{"decision": "pass", "receipt_path": null, "receipt_digest": null,'
        ' "findings": [], "task_trees": [], "license_evidence": [],'
        ' "source_manifest_digest": null, "product_metadata": null, "nan": NaN}'
    )
    with pytest.raises(AdmissionReportCorrupt):
        admission_report_from_document(document)


def test_admission_report_from_document_refuses_wrongly_typed_fields() -> None:
    document = json.loads(
        '{"decision": "pass", "receipt_path": null, "receipt_digest": null,'
        ' "findings": [], "task_trees": [], "license_evidence": [],'
        ' "source_manifest_digest": null, "product_metadata": {"title": "t",'
        ' "summary": "s", "source_publication_date": 20260907, "domain": null,'
        ' "category": null}}'
    )
    with pytest.raises(AdmissionReportCorrupt):
        admission_report_from_document(document)


def test_full_validation_refuses_duplicate_manifest_rows_for_one_task(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    task_root = tmp_path / "enterpriseops" / "tasks" / "incident-1"
    row = _incident_1_manifest_row(task_root)
    digests = _write_task_tree_manifest(tmp_path, [row, row])
    conversion_row = _conversion_index_row()
    conversion_row["task_tree_manifest_digest"] = digests["enterpriseops/incident-1"]
    definition = _rewrite_conversion_index(
        tmp_path, definition, receipt, [conversion_row]
    )

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert report.decision == "blocked"
    assert any(
        "duplicate rows" in detail
        for detail in _details(report, "conversion_index:coverage_mismatch")
    )


def test_full_validation_refuses_a_manifest_row_that_repeats_a_path(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    task_root = tmp_path / "enterpriseops" / "tasks" / "incident-1"
    row = _incident_1_manifest_row(task_root)
    files = list(row["files"])  # type: ignore[arg-type]
    row["files"] = [*files, files[0]]
    digests = _write_task_tree_manifest(tmp_path, [row])
    conversion_row = _conversion_index_row()
    conversion_row["task_tree_manifest_digest"] = digests["enterpriseops/incident-1"]
    definition = _rewrite_conversion_index(
        tmp_path, definition, receipt, [conversion_row]
    )

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert report.decision == "blocked"
    assert any(
        "repeats a path" in detail
        for detail in _details(report, "conversion_index:coverage_mismatch")
    )


def test_full_validation_hashes_only_a_file_whose_timestamps_moved(
    tmp_path: Path,
) -> None:
    definition, task_root = _admit_with_task_tree_manifest(tmp_path)
    moved = task_root / "task.toml"
    later = moved.stat().st_mtime_ns + 5 * 10**9
    os.utime(moved, ns=(later, later))

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert report.decision == "pass"


def test_full_validation_refuses_a_manifest_file_whose_size_changed(
    tmp_path: Path,
) -> None:
    definition, task_root = _admit_with_task_tree_manifest(tmp_path)
    with (task_root / "task.toml").open("ab") as handle:
        handle.write(b"\n# trailing edit\n")

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert report.decision == "blocked"
    assert any(
        "changed since the receipt" in detail
        for detail in _details(report, "conversion_index:coverage_mismatch")
    )


def test_full_validation_refuses_an_oversized_manifest_row_without_reading_it(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    task_root = tmp_path / "enterpriseops" / "tasks" / "incident-1"
    row = _incident_1_manifest_row(task_root)
    row["source_task_id"] = "x" * 4096
    digests = _write_task_tree_manifest(tmp_path, [row])
    conversion_row = _conversion_index_row()
    conversion_row["task_tree_manifest_digest"] = digests["enterpriseops/incident-1"]
    definition = _rewrite_conversion_index(
        tmp_path, definition, receipt, [conversion_row]
    )

    report = validate_dataset_admission(
        tmp_path,
        definition,
        mode="full",
        limits=ImportLimits(max_task_tree_manifest_line_bytes=1024),
    )

    assert report.decision == "blocked"
    details = _details(report, "conversion_index:coverage_mismatch")
    assert any("max_task_tree_manifest_line_bytes" in d for d in details)
    assert any("manifest is unavailable" in d for d in details)


def test_import_limits_bound_the_spot_check_and_manifest_line() -> None:
    with pytest.raises(ValueError):
        ImportLimits(tree_content_spot_check_files=-1)
    with pytest.raises(ValueError):
        ImportLimits(tree_content_spot_check_files=4096)
    with pytest.raises(ValueError):
        ImportLimits(max_task_tree_manifest_line_bytes=10)


def test_full_validation_ignores_the_sidecar_when_no_row_declares_a_manifest(
    tmp_path: Path,
) -> None:
    definition, _ = _write_valid_catalog(tmp_path)
    work_dir = tmp_path / "enterpriseops" / "_work"
    work_dir.mkdir(parents=True, exist_ok=True)
    (work_dir / "task-tree-manifests.jsonl").write_bytes(b"{" + b"x" * 5000 + b"\n")

    report = validate_dataset_admission(
        tmp_path,
        definition,
        mode="full",
        limits=ImportLimits(max_task_tree_manifest_line_bytes=1024),
    )

    assert report.decision == "pass"


def test_full_validation_refuses_a_manifest_row_naming_another_task(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    task_root = tmp_path / "enterpriseops" / "tasks" / "incident-1"
    row = _incident_1_manifest_row(task_root)
    row["source_task_id"] = "incident-2"
    digests = _write_task_tree_manifest(tmp_path, [row])
    conversion_row = _conversion_index_row()
    conversion_row["task_tree_manifest_digest"] = digests["enterpriseops/incident-1"]
    definition = _rewrite_conversion_index(
        tmp_path, definition, receipt, [conversion_row]
    )

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert report.decision == "blocked"
    assert any(
        "names a different task" in detail
        for detail in _details(report, "conversion_index:coverage_mismatch")
    )


def test_full_validation_stats_each_file_at_comparison_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    definition, task_root = _admit_with_task_tree_manifest(tmp_path)
    original_walk = admission_module._task_tree_stat_index
    calls = {"n": 0}

    def walk_then_edit(root_fd: int, logical: PurePosixPath) -> object:
        index = original_walk(root_fd, logical)
        calls["n"] += 1
        if calls["n"] == 1:
            with (task_root / "task.toml").open("ab") as handle:
                handle.write(b"\n# edited after the walk\n")
        return index

    monkeypatch.setattr(admission_module, "_task_tree_stat_index", walk_then_edit)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert report.decision == "blocked"
    assert any(
        "changed since the receipt" in detail
        for detail in _details(report, "conversion_index:coverage_mismatch")
    )


def test_full_validation_stops_scanning_a_sidecar_past_the_byte_ceiling(
    tmp_path: Path,
) -> None:
    definition, _ = _admit_with_task_tree_manifest(tmp_path)
    sidecar = tmp_path / "enterpriseops" / "_work" / "task-tree-manifests.jsonl"
    with sidecar.open("ab") as handle:
        for i in range(200):
            handle.write(
                b'{"files":[],"harbor_name":"junk/%d","source_task_id":"x"}\n' % i
            )

    report = validate_dataset_admission(
        tmp_path,
        definition,
        mode="full",
        limits=ImportLimits(
            max_task_tree_manifest_line_bytes=1024,
            max_task_tree_manifest_bytes=2048,
        ),
    )

    assert report.decision == "blocked"
    assert any(
        "max_task_tree_manifest_bytes" in detail
        for detail in _details(report, "conversion_index:coverage_mismatch")
    )


def test_stat_regular_at_refuses_a_file_that_changes_under_the_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "f").write_bytes(b"one")
    root_fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    original_close = admission_module._close_regular

    def replace_then_close(opened: object) -> bool:
        (tmp_path / "f").write_bytes(b"two-longer")
        return original_close(opened)

    monkeypatch.setattr(admission_module, "_close_regular", replace_then_close)
    try:
        assert admission_module._stat_regular_at(root_fd, PurePosixPath("f")) is None
    finally:
        os.close(root_fd)


def test_full_validation_refuses_a_file_edited_after_its_own_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    definition, task_root = _admit_with_task_tree_manifest(tmp_path)
    original_walk = admission_module._task_tree_stat_index
    calls = {"n": 0}

    def edit_before_final_walk(root_fd: int, logical: PurePosixPath) -> object:
        calls["n"] += 1
        if calls["n"] == 2:
            target = task_root / "task.toml"
            content = target.read_bytes()
            target.write_bytes(content[:-1] + b"#")  # same size, new bytes
        return original_walk(root_fd, logical)

    monkeypatch.setattr(
        admission_module, "_task_tree_stat_index", edit_before_final_walk
    )

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert report.decision == "blocked"
    assert any(
        "changed during validation" in detail
        for detail in _details(report, "conversion_index:coverage_mismatch")
    )


def _pin_tree_clocks(
    monkeypatch: pytest.MonkeyPatch, *, sidecar_ts_ns: int, now_ns: int
) -> None:
    """Pin sidecar and validation clocks for deterministic racy-clean tests."""
    original_index = admission_module._index_task_tree_manifests

    def pinned_index(
        context: admission_module._ValidationContext, wanted: frozenset[str]
    ) -> admission_module._TaskTreeManifestIndex:
        """Return the real sidecar index with its timestamp pinned."""
        index = original_index(context, wanted)
        index.sidecar_ts_ns = sidecar_ts_ns
        return index

    monkeypatch.setattr(admission_module, "_index_task_tree_manifests", pinned_index)
    monkeypatch.setattr(fs_clock, "fs_clock_now_ns", lambda: now_ns)


def _settle_tree_clocks(
    monkeypatch: pytest.MonkeyPatch, entries: list[dict[str, object]]
) -> None:
    """Advance sidecar and validation clocks past `entries` without sleeping."""
    latest_ns = max(
        max(int(str(e["mtime_ns"])), int(str(e["ctime_ns"]))) for e in entries
    )
    _pin_tree_clocks(
        monkeypatch,
        sidecar_ts_ns=latest_ns + 60 * 10**9,
        now_ns=latest_ns + 120 * 10**9,
    )


def _catalog_with_many_task_files(
    tmp_path: Path, extra_count: int = 12
) -> tuple[DatasetPipelineDefinition, Path, list[dict[str, object]], dict[str, object]]:
    """Build a valid catalog whose sole task has extra files past the spot check."""
    definition, receipt = _write_valid_catalog(tmp_path)
    task_root = tmp_path / "enterpriseops" / "tasks" / "incident-1"
    entries = _incident_1_manifest_files(task_root)
    for idx in range(extra_count):
        rel = f"extra_{idx:02d}.txt"
        payload = f"ORIG_{idx:02d}_payload".encode()
        path = task_root / rel
        path.write_bytes(payload)
        st = path.lstat()
        entries.append(
            {
                "path": rel,
                "size": st.st_size,
                "digest": _digest(payload),
                "mtime_ns": st.st_mtime_ns,
                "ctime_ns": st.st_ctime_ns,
            }
        )
    entries.sort(key=lambda item: str(item["path"]))
    return definition, task_root, entries, receipt


def test_full_validation_hashes_a_same_tick_rewrite_with_matching_stat_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unsampled same-tick rewrite with matching stat fields must be refused."""
    definition, task_root, entries, receipt = _catalog_with_many_task_files(tmp_path)
    tree_digest = admission_module._tree_digest_from_file_digests(
        [{"digest": str(e["digest"]), "path": str(e["path"])} for e in entries]
    )
    parsed_files = tuple(
        admission_module._TaskTreeManifestFile.model_validate_json(json.dumps(e))
        for e in entries
    )
    sampled = {
        f.path.as_posix()
        for f in admission_module._spot_check_sample(parsed_files, 8, tree_digest)
    }
    target_entry = next(
        e
        for e in entries
        if str(e["path"]).startswith("extra_") and str(e["path"]) not in sampled
    )
    target_path = task_root / str(target_entry["path"])
    # Rewrite same-size different bytes and pin manifest stat fields to the
    # rewritten file's real tick, matching a same-tick in-place overwrite.
    original_len = len(target_path.read_bytes())
    target_path.write_bytes(b"E" * original_len)
    rewritten_stat = target_path.lstat()
    target_entry["size"] = rewritten_stat.st_size
    target_entry["mtime_ns"] = rewritten_stat.st_mtime_ns
    target_entry["ctime_ns"] = rewritten_stat.st_ctime_ns

    row: dict[str, object] = {
        "source_task_id": "incident-1",
        "harbor_name": "enterpriseops/incident-1",
        "files": entries,
    }
    digests = _write_task_tree_manifest(tmp_path, [row])
    conversion_row = _conversion_index_row()
    conversion_row["task_tree_digest"] = tree_digest
    conversion_row["task_tree_manifest_digest"] = digests["enterpriseops/incident-1"]
    definition = _rewrite_conversion_index(
        tmp_path, definition, receipt, [conversion_row]
    )

    assert (
        rewritten_stat.st_size,
        rewritten_stat.st_mtime_ns,
        rewritten_stat.st_ctime_ns,
    ) == (
        target_entry["size"],
        target_entry["mtime_ns"],
        target_entry["ctime_ns"],
    )
    target_ts_ns = max(rewritten_stat.st_mtime_ns, rewritten_stat.st_ctime_ns)
    _pin_tree_clocks(
        monkeypatch, sidecar_ts_ns=target_ts_ns, now_ns=target_ts_ns + 60 * 10**9
    )
    report = validate_dataset_admission(
        tmp_path,
        definition,
        mode="full",
        limits=ImportLimits(tree_content_spot_check_files=8),
    )

    assert report.decision == "blocked"
    assert any(
        "changed since the receipt" in detail and str(target_entry["path"]) in detail
        for detail in _details(report, "conversion_index:coverage_mismatch")
    )


def test_full_validation_refuses_a_same_tick_edit_before_final_walk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A same-tick same-identity rewrite before the final walk must be refused."""
    definition, task_root = _admit_with_task_tree_manifest(tmp_path)
    original_walk = admission_module._task_tree_stat_index
    calls = {"n": 0}
    initial_toml_stat = (task_root / "task.toml").lstat()
    same_tick_ns = max(initial_toml_stat.st_mtime_ns, initial_toml_stat.st_ctime_ns)
    monkeypatch.setattr(fs_clock, "fs_clock_now_ns", lambda: same_tick_ns)

    def edit_in_same_tick(
        root_fd: int, logical: PurePosixPath
    ) -> dict[str, os.stat_result] | None:
        """Rewrite task.toml before the final walk while keeping its initial stat."""
        calls["n"] += 1
        if calls["n"] == 2:
            target = task_root / "task.toml"
            content = target.read_bytes()
            target.write_bytes(content[:-1] + b"#")
            index = original_walk(root_fd, logical)
            assert index is not None
            # Pin final_stat to the initial stat to deterministically simulate
            # an in-place rewrite inside the same kernel timestamp tick.
            index["task.toml"] = initial_toml_stat
            return index
        return original_walk(root_fd, logical)

    monkeypatch.setattr(admission_module, "_task_tree_stat_index", edit_in_same_tick)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert report.decision == "blocked"
    assert any(
        "changed during validation" in detail
        for detail in _details(report, "conversion_index:coverage_mismatch")
    )


def test_full_validation_refuses_a_coarse_quantum_edit_before_final_walk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A coarse-quantum same-sidecar edit before final walk must be refused."""
    definition, task_root = _admit_with_task_tree_manifest(tmp_path)
    original_walk = admission_module._task_tree_stat_index
    calls = {"n": 0}
    initial_toml_stat = (task_root / "task.toml").lstat()
    target_ts_ns = max(initial_toml_stat.st_mtime_ns, initial_toml_stat.st_ctime_ns)
    # Pin sidecar to the file's quantum and now 500 ms later (past 4 ms tick_ns),
    # simulating a 1 s filesystem quantum where now exceeds floor(Q) + tick_ns.
    _pin_tree_clocks(
        monkeypatch, sidecar_ts_ns=target_ts_ns, now_ns=target_ts_ns + 500_000_000
    )

    def edit_in_coarse_quantum(
        root_fd: int, logical: PurePosixPath
    ) -> dict[str, os.stat_result] | None:
        """Rewrite task.toml before final walk while keeping its first-loop stat."""
        calls["n"] += 1
        if calls["n"] == 2:
            target = task_root / "task.toml"
            content = target.read_bytes()
            target.write_bytes(content[:-1] + b"#")
            index = original_walk(root_fd, logical)
            assert index is not None
            index["task.toml"] = initial_toml_stat
            return index
        return original_walk(root_fd, logical)

    monkeypatch.setattr(
        admission_module, "_task_tree_stat_index", edit_in_coarse_quantum
    )

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert report.decision == "blocked"
    assert any(
        "changed during validation" in detail
        for detail in _details(report, "conversion_index:coverage_mismatch")
    )


def test_full_validation_skips_hashing_settled_unsampled_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Settled files outside the spot-check sample keep the 254-D stat fast path."""
    definition, _task_root, entries, receipt = _catalog_with_many_task_files(tmp_path)
    tree_digest = admission_module._tree_digest_from_file_digests(
        [{"digest": str(e["digest"]), "path": str(e["path"])} for e in entries]
    )
    row: dict[str, object] = {
        "source_task_id": "incident-1",
        "harbor_name": "enterpriseops/incident-1",
        "files": entries,
    }
    digests = _write_task_tree_manifest(tmp_path, [row])
    conversion_row = _conversion_index_row()
    conversion_row["task_tree_digest"] = tree_digest
    conversion_row["task_tree_manifest_digest"] = digests["enterpriseops/incident-1"]
    definition = _rewrite_conversion_index(
        tmp_path, definition, receipt, [conversion_row]
    )
    _settle_tree_clocks(monkeypatch, entries)
    hashed_paths: list[str] = []
    original_digest = admission_module._digest_regular_streaming

    def track_digest(
        root_fd: int, logical: PurePosixPath, max_bytes: int
    ) -> str | None:
        """Record each hashed path before delegating to the real streaming hash."""
        hashed_paths.append(logical.as_posix())
        return original_digest(root_fd, logical, max_bytes)

    monkeypatch.setattr(admission_module, "_digest_regular_streaming", track_digest)

    report = validate_dataset_admission(
        tmp_path,
        definition,
        mode="full",
        limits=ImportLimits(tree_content_spot_check_files=2),
    )

    assert report.decision == "pass"
    assert len(hashed_paths) == 2


def test_calibration_mode_blocks_same_tick_rewrite_preventing_promotion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Calibrated sync must refuse a same-tick rewrite rather than promoting it."""
    definition, task_root, entries, receipt = _catalog_with_many_task_files(tmp_path)
    task_id = "enterpriseops/incident-1"
    tree_digest = admission_module._tree_digest_from_file_digests(
        [{"digest": str(e["digest"]), "path": str(e["path"])} for e in entries]
    )
    parsed_files = tuple(
        admission_module._TaskTreeManifestFile.model_validate_json(json.dumps(e))
        for e in entries
    )
    sampled = {
        f.path.as_posix()
        for f in admission_module._spot_check_sample(parsed_files, 8, tree_digest)
    }
    target_entry = next(
        e
        for e in entries
        if str(e["path"]).startswith("extra_") and str(e["path"]) not in sampled
    )
    target_path = task_root / str(target_entry["path"])
    target_path.write_bytes(b"Z" * len(target_path.read_bytes()))
    rewritten_stat = target_path.lstat()
    target_entry["size"] = rewritten_stat.st_size
    target_entry["mtime_ns"] = rewritten_stat.st_mtime_ns
    target_entry["ctime_ns"] = rewritten_stat.st_ctime_ns

    row: dict[str, object] = {
        "source_task_id": "incident-1",
        "harbor_name": task_id,
        "files": entries,
    }
    digests = _write_task_tree_manifest(tmp_path, [row])
    conversion_row = _conversion_index_row()
    conversion_row["task_tree_digest"] = tree_digest
    conversion_row["task_tree_manifest_digest"] = digests[task_id]
    oracle_bytes = _canonical_bytes(
        {
            "kind": "oracle",
            "status": "passed",
            "task_ids": [task_id],
            "trials": [
                {
                    "exception_info": None,
                    "reward": 0.75,
                    "task_id": task_id,
                    "trial_name": "incident-1__cal",
                }
            ],
        }
    )
    (tmp_path / "enterpriseops" / "evidence" / "oracle.json").write_bytes(oracle_bytes)
    execution = receipt["execution_evidence"]
    assert isinstance(execution, dict)
    oracle_ref = execution["oracle"]
    assert isinstance(oracle_ref, dict)
    oracle_ref["calibration"] = {
        "controls": [{"expected_reward": 0.75, "task_id": task_id}],
        "kind": "derivation_only_semantic_oracle",
        "scope": "listed_tasks",
    }
    oracle_ref["digest"] = _digest(oracle_bytes)
    definition = _rewrite_conversion_index(
        tmp_path, definition, receipt, [conversion_row]
    )
    monkeypatch.setitem(
        admission_module._APPROVED_ORACLE_CALIBRATIONS,
        (definition.source_id, definition.source_revision),
        admission_module._OracleCalibrationApproval(
            catalog_dataset_id=definition.catalog_dataset_id,
            manifest_digest=str(receipt["output_inventory"]["manifest_digest"]),
            source_artifact_digests=frozenset(
                artifact["digest"]
                for artifact in receipt["source_inventory"]["artifacts"]
            ),
            task_identity_count=1,
            task_identity_digest=_task_identity_digest(task_id),
            task_tree_set_digest=admission_module._task_tree_set_digest(
                {task_id: tree_digest}
            ),
            conversion_mapping_digest=_conversion_mapping_digest(conversion_row),
            controls=((task_id, 0.75, tree_digest),),
        ),
    )

    target_ts_ns = max(rewritten_stat.st_mtime_ns, rewritten_stat.st_ctime_ns)
    _pin_tree_clocks(
        monkeypatch, sidecar_ts_ns=target_ts_ns, now_ns=target_ts_ns + 60 * 10**9
    )
    report = validate_dataset_admission(
        tmp_path,
        definition,
        mode="calibration",
        limits=ImportLimits(tree_content_spot_check_files=8),
    )

    assert report.decision == "blocked"
    assert any(
        "changed since the receipt" in detail and str(target_entry["path"]) in detail
        for detail in _details(report, "conversion_index:coverage_mismatch")
    )


def test_fs_clock_helpers_report_positive_ns_and_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shared fs_clock helpers select the platform clock, scale ns, and fall back."""
    seen_now: list[int] = []
    seen_res: list[int] = []

    def fake_gettime_ns(clock_id: int) -> int:
        """Record clock_id and return a deterministic nanosecond timestamp."""
        seen_now.append(clock_id)
        return 1_700_000_000_000_000_000 + clock_id

    def fake_getres(clock_id: int) -> float:
        """Record clock_id and return a fractional millisecond resolution."""
        seen_res.append(clock_id)
        return 0.004 if clock_id == 5 else 0.0000015

    monkeypatch.setattr(time, "clock_gettime_ns", fake_gettime_ns)
    monkeypatch.setattr(time, "clock_getres", fake_getres)
    monkeypatch.setattr(sys, "platform", "linux")
    assert fs_clock.fs_clock_now_ns() == 1_700_000_000_000_000_005
    assert fs_clock.fs_clock_resolution_ns() == 4_000_000
    assert seen_now == [5]
    assert seen_res == [5]

    monkeypatch.setattr(sys, "platform", "darwin")
    assert fs_clock.fs_clock_now_ns() == 1_700_000_000_000_000_000 + time.CLOCK_REALTIME
    assert fs_clock.fs_clock_resolution_ns() == 1_500
    assert seen_now[-1] == time.CLOCK_REALTIME
    assert seen_res[-1] == time.CLOCK_REALTIME

    def coarse_fails_res(clock_id: int) -> float:
        """Fail coarse clock resolution while keeping CLOCK_REALTIME available."""
        if clock_id == 5:
            raise OSError("coarse unsupported")
        return 1e-10

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(time, "clock_getres", coarse_fails_res)
    assert fs_clock.fs_clock_resolution_ns() == 1

    def fail_clock_id(_clock_id: int) -> int:
        """Simulate a platform where clock_gettime_ns and clock_getres fail."""
        raise OSError("unsupported clock")

    monkeypatch.setattr(time, "clock_gettime_ns", fail_clock_id)
    monkeypatch.setattr(time, "clock_getres", fail_clock_id)
    monkeypatch.setattr(time, "time_ns", lambda: 42_000_000)
    assert fs_clock.fs_clock_now_ns() == 42_000_000
    assert fs_clock.fs_clock_resolution_ns() == 1
