from __future__ import annotations

import copy
import hashlib
import json
from pathlib import PurePosixPath

import pytest
from pydantic import ValidationError

from ge_api.services.dataset_admission import (
    AdmissionFinding,
    AdmissionReceipt,
    build_admission_report,
)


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
