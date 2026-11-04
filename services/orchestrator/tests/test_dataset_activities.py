from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from uuid import uuid4

import pytest
from temporalio import activity
from temporalio.exceptions import ApplicationError

from ge_api.services.dataset_admission import (
    AdmissionFinding,
    AdmissionReport,
    AdmissionTaskTree,
    ResolvedProductMetadata,
    admission_report_from_document,
    validate_dataset_admission,
)
from ge_api.services.harbor_dataset_curate import CurationRefused
from ge_api.services.harbor_dataset_import import (
    ImportDiagnostic,
    ImportLimits,
    ImportReport,
)
from ge_api.settings import ApiSettings
from ge_core.dataset_pipeline import DatasetPipelineDefinition as PipelineContract
from ge_core.layer_manifest import LayerEntry
from ge_core.ports.identity import Role
from ge_orchestrator.dataset_activities import (
    _ATTEMPT_CANCELLED,
    DatasetActivities,
    _approved_source_published_at,
    _attempt_root,
    _contained,
    _curate_atomically,
    _curation_relative_license_evidence,
    _expected_manifest_digest,
    _heartbeating,
    _marker,
    _pinned_definition,
    _sweep_stale_attempts,
    _task_total,
)
from ge_orchestrator.dataset_activities import (
    _HEARTBEAT_INTERVAL as _PRODUCTION_INTERVAL,
)
from ge_orchestrator.dataset_workflow import (
    _HEARTBEAT_TIMEOUT,
    DatasetCancellationInput,
    DatasetFailureInput,
    DatasetWorkflowInput,
)

#: The refusal message is the first finding's detail, which the app now shows.
_FIRST_FINDING_DETAIL = {
    "admission_receipt:digest_mismatch": (
        "receipt bytes do not match the catalog digest"
    ),
    "conversion_index:coverage_mismatch": (
        "conversion index omits a declared source member"
    ),
    "execution_evidence:nop_incomplete": (
        "nop evidence does not cover the real-agent tasks"
    ),
    "output_inventory:task_count_mismatch": "task_index digest differs",
}


def _canonical_bytes(value: object) -> bytes:
    return json.dumps(value, separators=(",", ":"), sort_keys=True).encode() + b"\n"


def _digest(value: bytes) -> str:
    return f"sha256:{hashlib.sha256(value).hexdigest()}"


def _workflow_input(
    *,
    run_id: str,
    definition_id: str,
    definition: dict[str, object] | None = None,
) -> DatasetWorkflowInput:
    return DatasetWorkflowInput(
        run_id=run_id,
        definition_id=definition_id,
        definition={} if definition is None else definition,
        taxonomy_task_budget=100,
    )


def _curated_fixture(out_root: Path) -> SimpleNamespace:
    out_root.mkdir(parents=True, exist_ok=True)
    (out_root / "harbor-dataset-manifest.v1.json").write_text("{}")
    entries = (
        LayerEntry(
            path="instruction.md",
            digest=_digest(b"Resolve the assigned incident."),
        ),
        LayerEntry(
            path="task.toml",
            digest=_digest(
                b'name = "incident-1"\n\n[verifier.environment]\ntype = "local"\n'
            ),
        ),
        LayerEntry(path="tests/test.sh", digest=_digest(b"#!/bin/sh\nexit 0\n")),
    )
    manifest_bytes = (
        "[dataset]\n"
        'name = "enterpriseops/enterpriseops"\n'
        'version = "1.0.0"\n'
        'description = "Admission fixture."\n\n'
        "[[tasks]]\n"
        'name = "enterpriseops/incident-1"\n'
        f'digest = "sha256:{"f" * 64}"\n'
    ).encode()
    return SimpleNamespace(
        manifest_digest="sha256:" + "a" * 64,
        manifest=SimpleNamespace(
            dataset=SimpleNamespace(
                source_revision=SimpleNamespace(
                    kind="sha256",
                    value=hashlib.sha256(manifest_bytes).hexdigest(),
                )
            ),
            tasks=[
                SimpleNamespace(
                    harbor_name="enterpriseops/incident-1",
                    bundle_path="tasks/incident-1",
                )
            ],
            conversion_failures=[],
        ),
        entries={"tasks/incident-1": entries},
        metrics=SimpleNamespace(
            logical_bytes=0,
            unique_bytes=0,
            dedup_ratio=1.0,
            walk_seconds=0.0,
        ),
    )


def _typed_source_value(value: object) -> object:
    if isinstance(value, str):
        return ["string", value]
    if isinstance(value, list):
        return ["array", [_typed_source_value(item) for item in value]]
    if isinstance(value, dict):
        return [
            "object",
            [[key, _typed_source_value(value[key])] for key in sorted(value)],
        ]
    raise TypeError("unsupported fixture source value")


def _write_valid_catalog(
    catalog_root: Path,
) -> tuple[PipelineContract, dict[str, object]]:
    dataset_root = catalog_root / "enterpriseops"
    task_root = dataset_root / "tasks" / "incident-1"
    evidence_root = dataset_root / "evidence"
    source_root = dataset_root / "source"
    (task_root / "tests").mkdir(parents=True)
    evidence_root.mkdir()
    source_root.mkdir()

    source_row = {
        "category": "service-management",
        "prompt": "Resolve the assigned incident.",
        "source_publication_date": "2025-04-01",
        "task_id": "incident-1",
    }
    source_bytes = _canonical_bytes(source_row)
    instruction = b"Resolve the assigned incident."
    task_toml = b'name = "incident-1"\n\n[verifier.environment]\ntype = "local"\n'
    test_script = b"#!/bin/sh\nexit 0\n"
    task_tree = [
        {"digest": _digest(instruction), "path": "instruction.md"},
        {"digest": _digest(task_toml), "path": "task.toml"},
        {"digest": _digest(test_script), "path": "tests/test.sh"},
    ]
    source_identity = _digest(
        _canonical_bytes(
            _typed_source_value({"fields": [["task_id", source_row["task_id"]]]})
        )
    )
    conversion_row = {
        "grader_only": [],
        "harbor_name": "enterpriseops/incident-1",
        "instruction_digest": _digest(instruction),
        "source_artifact": "enterpriseops/source/tasks.jsonl",
        "source_identity": source_identity,
        "source_task_id": "incident-1",
        "source_values_digest": _digest(
            _canonical_bytes(_typed_source_value(source_row))
        ),
        "task_files": [],
        "task_tree_digest": _digest(_canonical_bytes(task_tree)),
    }
    conversion_bytes = _canonical_bytes(conversion_row)
    manifest_bytes = (
        "[dataset]\n"
        'name = "enterpriseops/enterpriseops"\n'
        'version = "1.0.0"\n'
        'description = "Admission fixture."\n\n'
        "[[tasks]]\n"
        'name = "enterpriseops/incident-1"\n'
        f'digest = "sha256:{"f" * 64}"\n'
    ).encode()
    harbor_task = {
        "environment_subtype": "browser",
        "instruction": "Resolve the assigned incident.",
        "name": "enterpriseops/incident-1",
        "source_task_id": "incident-1",
    }
    task_index_bytes = _canonical_bytes([harbor_task])
    nop = {
        "kind": "nop",
        "status": "passed",
        "task_ids": ["enterpriseops/incident-1"],
    }
    oracle = {
        "kind": "oracle",
        "status": "passed",
        "task_ids": ["enterpriseops/incident-1"],
    }
    agents = [
        {
            "agent": agent,
            "environment_subtype": "browser",
            "kind": "real_agent",
            "task_id": "enterpriseops/incident-1",
        }
        for agent in ("agent-a", "agent-b", "agent-c")
    ]
    receipt = {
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
                        "columns": sorted(source_row),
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
            "digest": _digest(conversion_bytes),
            "path": "enterpriseops/conversion-index.jsonl",
            "source_identity_count": 1,
            "task_identity_count": 1,
        },
        "output_inventory": {
            "environment_subtypes": ["browser"],
            "manifest_digest": _digest(manifest_bytes),
            "required_task_files": ["task.toml"],
            "task_count": 1,
            "task_identity_digest": _digest(
                _canonical_bytes(["enterpriseops/incident-1"])
            ),
            "task_index_digest": _digest(task_index_bytes),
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
                "digest": _digest(_canonical_bytes(nop)),
                "path": "enterpriseops/evidence/nop.json",
            },
            "oracle": {
                "digest": _digest(_canonical_bytes(oracle)),
                "path": "enterpriseops/evidence/oracle.json",
            },
            "real_agents": [
                {
                    "digest": _digest(_canonical_bytes(summary)),
                    "environment_subtype": "browser",
                    "path": f"enterpriseops/evidence/{summary['agent']}.json",
                }
                for summary in agents
            ],
        },
        "decision": {"blockers": [], "status": "pass"},
    }

    (task_root / "instruction.md").write_bytes(instruction)
    (task_root / "task.toml").write_bytes(task_toml)
    (task_root / "tests/test.sh").write_bytes(test_script)
    (source_root / "tasks.jsonl").write_bytes(source_bytes)
    (dataset_root / "tasks/dataset.toml").write_bytes(manifest_bytes)
    (dataset_root / "task-index.json").write_bytes(task_index_bytes)
    (dataset_root / "conversion-index.jsonl").write_bytes(conversion_bytes)
    (dataset_root / "README.md").write_text("Source publication date: 2025-04-01\n")
    (evidence_root / "nop.json").write_bytes(_canonical_bytes(nop))
    (evidence_root / "oracle.json").write_bytes(_canonical_bytes(oracle))
    for summary in agents:
        (evidence_root / f"{summary['agent']}.json").write_bytes(
            _canonical_bytes(summary)
        )
    receipt_bytes = _canonical_bytes(receipt)
    (dataset_root / "admission.json").write_bytes(receipt_bytes)
    definition = PipelineContract(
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


def test_curation_relative_license_evidence_rebases_dataset_root_prefix() -> None:
    """Ticket 134 P2-a: admission's dataset-root-relative paths must match
    what curation itself reads relative to `source_root`, not the raw receipt path."""
    context = SimpleNamespace(
        definition=SimpleNamespace(dataset_root=PurePosixPath("enterpriseops"))
    )
    admission_report = SimpleNamespace(
        license_evidence=(
            ("enterpriseops/README.md", "sha256:" + "a" * 64),
            ("enterpriseops/tasks/LICENSE", "sha256:" + "b" * 64),
        )
    )

    result = _curation_relative_license_evidence(context, admission_report)

    assert result == {
        "README.md": "sha256:" + "a" * 64,
        "tasks/LICENSE": "sha256:" + "b" * 64,
    }


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        ("source_revision", "b" * 40),
        ("admission_digest", "sha256:" + "0" * 64),
        ("readiness", "blocked"),
    ],
)
def test_pinned_definition_rejects_catalog_retargeting(
    tmp_path: Path, field: str, replacement: str
) -> None:
    definition, _ = _write_valid_catalog(tmp_path)
    current = SimpleNamespace(
        **definition.model_dump(mode="json"),
        active=True,
    )
    request = _workflow_input(
        run_id="run",
        definition_id="definition",
        definition=definition.model_dump(mode="json"),
    )
    assert _pinned_definition(request, current) == definition
    setattr(current, field, replacement)

    with pytest.raises(ApplicationError) as caught:
        _pinned_definition(request, current)

    assert caught.value.type == "catalog_definition_drift"
    assert caught.value.non_retryable is True


def test_pinned_definition_rejects_inactive_catalog_row(tmp_path: Path) -> None:
    definition, _ = _write_valid_catalog(tmp_path)
    current = SimpleNamespace(
        **definition.model_dump(mode="json"),
        active=False,
    )
    request = _workflow_input(
        run_id="run",
        definition_id="definition",
        definition=definition.model_dump(mode="json"),
    )

    with pytest.raises(ApplicationError) as caught:
        _pinned_definition(request, current)

    assert caught.value.type == "catalog_definition_drift"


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


@pytest.mark.parametrize(
    ("relative_path", "expected_code"),
    [
        (
            "enterpriseops/admission.json",
            "admission_receipt:digest_mismatch",
        ),
        (
            "enterpriseops/source/tasks.jsonl",
            "conversion_index:coverage_mismatch",
        ),
        (
            "enterpriseops/evidence/nop.json",
            "execution_evidence:nop_incomplete",
        ),
        (
            "enterpriseops/task-index.json",
            "output_inventory:task_count_mismatch",
        ),
    ],
    ids=["receipt", "source", "evidence", "output"],
)
async def test_prepare_revalidates_admission_before_side_effects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    relative_path: str,
    expected_code: str,
) -> None:
    definition, _ = _write_valid_catalog(tmp_path)
    mutated = tmp_path / relative_path
    mutated.write_bytes(mutated.read_bytes() + b" ")
    persisted = SimpleNamespace(**definition.model_dump(mode="json"))
    context = SimpleNamespace(
        source_root=tmp_path / "enterpriseops",
        source_tasks_path=PurePosixPath("tasks"),
        definition=persisted,
    )
    activities = DatasetActivities(
        settings=SimpleNamespace(dataset_catalog_root=tmp_path)  # type: ignore[arg-type]
    )

    async def load_context(request: DatasetWorkflowInput):
        return context

    async def forbidden_update(run_id: str, **values: object) -> None:
        raise AssertionError((run_id, values))

    async def forbidden_metadata(source_id: str, revision: str):
        raise AssertionError((source_id, revision))

    monkeypatch.setattr(activities, "_context", load_context)
    monkeypatch.setattr(activities, "_update", forbidden_update)
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.resolve_source_metadata",
        forbidden_metadata,
    )

    with pytest.raises(ApplicationError) as caught:
        await activities.prepare(
            _workflow_input(run_id="run", definition_id="definition")
        )

    assert caught.value.type == expected_code
    assert caught.value.message == _FIRST_FINDING_DETAIL[expected_code]
    assert caught.value.non_retryable is True


class _ReachedExpunge(Exception):
    pass


@pytest.mark.parametrize("role", [Role.CONTRIBUTOR, Role.DEV])
async def test_context_rejects_a_requester_demoted_after_enqueue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, role: Role
) -> None:
    definition, _ = _write_valid_catalog(tmp_path / "catalog")
    definition_id = uuid4()
    run_id = uuid4()
    definition_row = SimpleNamespace(
        **definition.model_dump(mode="python"),
        definition_id=definition_id,
        active=True,
    )
    run = SimpleNamespace(
        run_id=run_id,
        definition_id=definition_id,
        requested_by="demoted-admin",
    )

    class Session:
        async def get(self, model: object, identity: object):
            name = getattr(model, "__name__", "")
            if name == "DatasetPipelineDefinition":
                return definition_row
            if name == "DatasetPipelineRun":
                return run
            if name == "User":
                return SimpleNamespace(user_id="requester", role=role)
            raise AssertionError((model, identity))

        def expunge(self, value: object) -> None:
            raise _ReachedExpunge(value)

    @asynccontextmanager
    async def fake_session_scope(settings):
        del settings
        yield Session()

    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.session_scope", fake_session_scope
    )
    activities = DatasetActivities(
        settings=SimpleNamespace(  # type: ignore[arg-type]
            dataset_catalog_root=tmp_path / "catalog",
            dataset_envelope_root=tmp_path / "envelopes",
        )
    )
    request = _workflow_input(
        run_id=str(run_id),
        definition_id=str(definition_id),
        definition=definition.model_dump(mode="json"),
    )

    if role is Role.DEV:
        # A dev holds the operator boundary, so the check passes.
        with pytest.raises(_ReachedExpunge):
            await activities._context(request)
        return
    with pytest.raises(ApplicationError) as caught:
        await activities._context(request)

    assert caught.value.type == "dataset_requester_not_admin"
    assert caught.value.non_retryable is True


async def test_prepare_force_add_preserves_findings_and_continues(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    definition, _ = _write_valid_catalog(tmp_path)
    evidence = tmp_path / "enterpriseops/evidence/oracle.json"
    evidence.write_bytes(evidence.read_bytes() + b" ")
    context = SimpleNamespace(
        source_root=tmp_path / "enterpriseops",
        source_tasks_path=PurePosixPath("tasks"),
        definition=SimpleNamespace(**definition.model_dump(mode="json")),
        run=SimpleNamespace(force_add=True),
    )
    activities = DatasetActivities(
        settings=SimpleNamespace(dataset_catalog_root=tmp_path)  # type: ignore[arg-type]
    )
    updates: list[dict[str, object]] = []
    published_at = datetime(2025, 4, 1, tzinfo=UTC)

    async def load_context(request: DatasetWorkflowInput):
        return context

    async def record_update(run_id: str, **values: object) -> None:
        updates.append(values)

    async def resolve_metadata(source_id: str, revision: str):
        return SimpleNamespace(published_at=published_at)

    monkeypatch.setattr(activities, "_context", load_context)
    monkeypatch.setattr(activities, "_update", record_update)
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.resolve_source_metadata",
        resolve_metadata,
    )

    assert (
        await activities.prepare(
            _workflow_input(run_id="run", definition_id="definition")
        )
        == 1
    )
    # The fresh report is persisted first, on its own; the stage update follows.
    assert set(updates[0]) == {
        "admission_report",
        "admission_report_digest",
        "admission_report_body_digest",
    }
    assert updates[1] == {
        "preserve_cancel_requested": True,
        "status": "running",
        "stage": "prepare",
        "started_at": updates[1]["started_at"],
        "source_published_at": published_at,
    }
    # The findings this fixture triggers (a tampered evidence file) survive
    # into the persisted report -- force_add bypassed the gate, not the record.
    raw_report = updates[0]["admission_report"]
    assert isinstance(raw_report, str)
    persisted_report = json.loads(raw_report)
    assert persisted_report["decision"] == "blocked"
    assert persisted_report["findings"]
    assert updates[0]["admission_report_digest"] == persisted_report["receipt_digest"]
    assert updates[0]["admission_report_body_digest"] == _digest(raw_report.encode())


async def test_prepare_force_add_does_not_bypass_receipt_tampering(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    definition, _ = _write_valid_catalog(tmp_path)
    receipt = tmp_path / "enterpriseops/admission.json"
    receipt.write_bytes(receipt.read_bytes() + b" ")
    context = SimpleNamespace(
        source_root=tmp_path / "enterpriseops",
        source_tasks_path=PurePosixPath("tasks"),
        definition=SimpleNamespace(**definition.model_dump(mode="json")),
        run=SimpleNamespace(force_add=True),
    )
    activities = DatasetActivities(
        settings=SimpleNamespace(dataset_catalog_root=tmp_path)  # type: ignore[arg-type]
    )

    async def load_context(request: DatasetWorkflowInput):
        return context

    async def forbidden_update(run_id: str, **values: object) -> None:
        raise AssertionError((run_id, values))

    monkeypatch.setattr(activities, "_context", load_context)
    monkeypatch.setattr(activities, "_update", forbidden_update)

    with pytest.raises(ApplicationError) as caught:
        await activities.prepare(
            _workflow_input(run_id="run", definition_id="definition")
        )

    assert caught.value.type == "admission_receipt:digest_mismatch"


async def test_force_add_does_not_bypass_oracle_calibration_authorization(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    definition, _ = _write_valid_catalog(tmp_path)
    report = AdmissionReport(
        decision="blocked",
        receipt_path="enterpriseops/admission.json",
        receipt_digest=definition.admission_digest,
        findings=(
            AdmissionFinding(
                code="oracle_calibration:approval_mismatch",
                detail="oracle calibration does not match a server-owned approval",
                evidence_path="enterpriseops/evidence/oracle.json",
            ),
        ),
        report_bytes=b"{}\n",
        product_metadata=ResolvedProductMetadata(
            title="EnterpriseOps",
            summary="Admission fixture.",
            source_publication_date="2025-04-01",
            domain="IT",
            category="service-management",
        ),
        task_trees=(
            AdmissionTaskTree(
                identity="enterpriseops/incident-1", digest="sha256:" + "f" * 64
            ),
        ),
        source_manifest_digest="sha256:" + "e" * 64,
    )
    context = SimpleNamespace(
        definition=SimpleNamespace(**definition.model_dump(mode="json")),
        run=SimpleNamespace(force_add=True),
    )
    activities = DatasetActivities(
        settings=SimpleNamespace(dataset_catalog_root=tmp_path)  # type: ignore[arg-type]
    )
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.validate_dataset_admission",
        lambda *args, **kwargs: report,
    )

    with pytest.raises(ApplicationError) as caught:
        await activities._full_admission_report(context)  # type: ignore[arg-type]

    assert caught.value.type == "oracle_calibration:approval_mismatch"


async def test_full_admission_uses_the_configured_task_byte_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Full admission enforces the activity settings' per-task byte limit."""
    definition, _ = _write_valid_catalog(tmp_path)
    seen: list[ImportLimits] = []

    def fake_validate(*args: object, **kwargs: object) -> AdmissionReport:
        """Capture the limits and stop before any real validation."""
        seen.append(kwargs["limits"])  # type: ignore[arg-type]
        raise RuntimeError("stop after capturing limits")

    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.validate_dataset_admission", fake_validate
    )
    context = SimpleNamespace(
        definition=SimpleNamespace(**definition.model_dump(mode="json")),
        run=SimpleNamespace(force_add=False),
    )
    activities = DatasetActivities(
        settings=ApiSettings(
            dataset_catalog_root=tmp_path, dataset_max_task_bytes=16 * 1024**3
        )
    )

    with pytest.raises(RuntimeError):
        await activities._full_admission_report(context)  # type: ignore[arg-type]

    assert seen[0].max_task_bytes == 16 * 1024**3


def test_task_byte_limit_setting_is_hidden_and_defaults_to_8_gib() -> None:
    """The setting defaults to 8 GiB, stays out of dumps, and feeds ImportLimits."""
    assert ApiSettings().dataset_max_task_bytes == 8 * 1024**3
    assert ImportLimits.from_settings(ApiSettings()).max_task_bytes == 8 * 1024**3
    assert ImportLimits.from_settings(SimpleNamespace()).max_task_bytes == 8 * 1024**3
    settings = ApiSettings(dataset_max_task_bytes=16 * 1024**3)
    assert ImportLimits.from_settings(settings).max_task_bytes == 16 * 1024**3
    assert "dataset_max_task_bytes" not in settings.model_dump()


def test_task_byte_limit_reads_its_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    """`GE_API_DATASET_MAX_TASK_BYTES` sets the per-task byte limit."""
    monkeypatch.setenv("GE_API_DATASET_MAX_TASK_BYTES", str(16 * 1024**3))

    assert ApiSettings().dataset_max_task_bytes == 16 * 1024**3


async def test_full_admission_refusal_carries_the_finding_detail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refusal's type is the finding code and its message is the detail."""
    definition, _ = _write_valid_catalog(tmp_path)
    report = AdmissionReport(
        decision="blocked",
        receipt_path="enterpriseops/admission.json",
        receipt_digest=definition.admission_digest,
        findings=(
            AdmissionFinding(
                code="output_inventory:limit_exceeded",
                detail="task ale/big exceeds max_task_bytes (9 bytes > 8)",
                evidence_path="enterpriseops/task-index.json",
            ),
        ),
        report_bytes=b"{}\n",
    )
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.validate_dataset_admission",
        lambda *args, **kwargs: report,
    )
    context = SimpleNamespace(
        definition=SimpleNamespace(**definition.model_dump(mode="json")),
        run=SimpleNamespace(force_add=False),
    )
    activities = DatasetActivities(
        settings=SimpleNamespace(dataset_catalog_root=tmp_path)  # type: ignore[arg-type]
    )

    with pytest.raises(ApplicationError) as caught:
        await activities._full_admission_report(context)  # type: ignore[arg-type]

    assert caught.value.type == "output_inventory:limit_exceeded"
    assert caught.value.message == "task ale/big exceeds max_task_bytes (9 bytes > 8)"


async def test_mark_failed_persists_the_error_detail() -> None:
    """mark_failed writes the detail beside the code for the settings page."""
    activities = DatasetActivities(settings=SimpleNamespace())  # type: ignore[arg-type]
    updates: list[dict[str, object]] = []

    async def record_update(run_id: str, **values: object) -> None:
        """Keep the values mark_failed writes."""
        updates.append(values)

    activities._update = record_update  # type: ignore[method-assign]

    await activities.mark_failed(
        DatasetFailureInput(
            run_id="run", definition_id="definition", error_code="c", error_detail="d"
        )
    )

    assert updates[0]["error_code"] == "c"
    assert updates[0]["error_detail"] == "d"


async def test_catalog_sync_loads_the_catalog_under_the_settings_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Catalog sync admits under the activity's own per-task byte limit."""
    seen: list[tuple[Path, ImportLimits]] = []

    def load(root: Path, limits: ImportLimits) -> SimpleNamespace:
        """Record the root and limits instead of reading a catalog."""
        seen.append((root, limits))
        return SimpleNamespace(catalog_digest="sha256:" + "0" * 64)

    @asynccontextmanager
    async def fake_session_scope(settings):
        """Yield a stand-in session."""
        del settings
        yield SimpleNamespace()

    async def replace_snapshot(session, snapshot):
        """Report one active entry without touching a database."""
        del session, snapshot
        return SimpleNamespace(active=1, blocked=0)

    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.load_catalog_snapshot", load
    )
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.session_scope", fake_session_scope
    )
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.replace_catalog_snapshot", replace_snapshot
    )
    activities = DatasetActivities(
        settings=SimpleNamespace(  # type: ignore[arg-type]
            dataset_catalog_root=tmp_path, dataset_max_task_bytes=16 * 1024**3
        )
    )

    await activities.catalog_sync()

    assert seen[0][0] == tmp_path
    assert seen[0][1].max_task_bytes == 16 * 1024**3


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
    definition, _ = _write_valid_catalog(tmp_path)
    context = SimpleNamespace(
        source_root=tmp_path / "enterpriseops",
        source_tasks_path=PurePosixPath("tasks"),
        definition=SimpleNamespace(**definition.model_dump(mode="json")),
    )
    activities = DatasetActivities(
        settings=SimpleNamespace(dataset_catalog_root=tmp_path)  # type: ignore[arg-type]
    )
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
        assert source_id == "ServiceNow/BrowserGym"
        assert revision == "a" * 40
        return SimpleNamespace(published_at=published_at)

    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.resolve_source_metadata",
        resolve_metadata,
    )

    assert (
        await activities.prepare(
            _workflow_input(run_id="run", definition_id="definition")
        )
        == 1
    )
    assert updates[-1][0] is True
    assert updates[-1][1]["status"] == "running"
    assert updates[-1][1]["source_published_at"] == published_at


async def test_prepare_keeps_the_resolved_date_when_a_retry_resolves_none(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retry whose lookup finds no date keeps the run's stored one."""
    definition, _ = _write_valid_catalog(tmp_path)
    resolved = datetime(2026, 6, 18, 21, 9, 53, tzinfo=UTC)
    context = SimpleNamespace(
        source_root=tmp_path / "enterpriseops",
        source_tasks_path=PurePosixPath("tasks"),
        definition=SimpleNamespace(**definition.model_dump(mode="json")),
        run=SimpleNamespace(source_published_at=resolved),
    )
    activities = DatasetActivities(
        settings=SimpleNamespace(dataset_catalog_root=tmp_path)  # type: ignore[arg-type]
    )
    updates: list[dict[str, object]] = []

    async def load_context(request: DatasetWorkflowInput):
        """Serve the prepared context."""
        return context

    async def record_update(run_id: str, **values: object) -> None:
        """Record the run update."""
        updates.append(values)

    async def resolve_nothing(source_id: str, revision: str):
        """Resolve no date, as a failed lookup does."""
        return SimpleNamespace(published_at=None)

    monkeypatch.setattr(activities, "_context", load_context)
    monkeypatch.setattr(activities, "_update", record_update)
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.resolve_source_metadata",
        resolve_nothing,
    )

    await activities.prepare(_workflow_input(run_id="run", definition_id="definition"))

    assert updates[-1]["source_published_at"] == resolved


async def test_curate_reuses_a_complete_envelope_with_authoritative_report(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog_root = tmp_path / "catalog"
    definition, _ = _write_valid_catalog(catalog_root)
    report = validate_dataset_admission(
        catalog_root,
        definition,
        mode="full",
        limits=ImportLimits(),
    )
    envelope = tmp_path / "envelope"
    envelope.mkdir()
    raw = json.dumps({"tasks": [], "conversion_failures": []}).encode()
    (envelope / "harbor-dataset-manifest.v1.json").write_bytes(raw)
    (envelope / "admission-report.v1.json").write_bytes(report.report_bytes)
    context = SimpleNamespace(
        envelope_root=envelope,
        source_root=catalog_root / "enterpriseops",
        source_tasks_path=PurePosixPath("tasks"),
        definition=SimpleNamespace(**definition.model_dump(mode="json")),
        run=SimpleNamespace(source_published_at=None),
    )
    activities = DatasetActivities(
        settings=SimpleNamespace(  # type: ignore[arg-type]
            dataset_catalog_root=catalog_root
        )
    )
    updates: list[dict[str, object]] = []

    async def load_context(request: DatasetWorkflowInput):
        return context

    async def record_update(run_id: str, **values: object) -> None:
        updates.append(values)

    monkeypatch.setattr(activities, "_context", load_context)
    monkeypatch.setattr(activities, "_update", record_update)

    def recurate(source_root, out_root, **kwargs):
        del source_root, kwargs
        candidate = _curated_fixture(Path(out_root))
        candidate.manifest_digest = _digest(raw)
        Path(out_root, "harbor-dataset-manifest.v1.json").write_bytes(raw)
        return candidate

    monkeypatch.setattr("ge_orchestrator.dataset_activities.curate_dataset", recurate)

    result = await activities.curate(
        _workflow_input(run_id="run", definition_id="definition")
    )

    assert result.manifest_digest == f"sha256:{hashlib.sha256(raw).hexdigest()}"
    assert updates[-1]["stage"] == "curate"


async def test_curate_reuses_prepares_persisted_report_without_revalidating(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """254-F: one full-mode validation shared by prepare and curate, not one each."""
    catalog_root = tmp_path / "catalog"
    definition, _ = _write_valid_catalog(catalog_root)
    persisted_definition = SimpleNamespace(**definition.model_dump(mode="json"))
    activities = DatasetActivities(
        settings=SimpleNamespace(  # type: ignore[arg-type]
            dataset_catalog_root=catalog_root
        )
    )
    validations = 0
    real_validate = validate_dataset_admission

    def counting_validate(*args: object, **kwargs: object):
        nonlocal validations
        validations += 1
        return real_validate(*args, **kwargs)

    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.validate_dataset_admission",
        counting_validate,
    )

    prepare_context = SimpleNamespace(
        source_root=catalog_root / "enterpriseops",
        source_tasks_path=PurePosixPath("tasks"),
        definition=persisted_definition,
        run=SimpleNamespace(source_published_at=None),
    )
    prepare_updates: list[dict[str, object]] = []

    async def load_prepare_context(request: DatasetWorkflowInput):
        return prepare_context

    async def record_prepare_update(run_id: str, **values: object) -> None:
        prepare_updates.append(values)

    async def resolve_metadata(source_id: str, revision: str):
        return SimpleNamespace(published_at=None)

    monkeypatch.setattr(activities, "_context", load_prepare_context)
    monkeypatch.setattr(activities, "_update", record_prepare_update)
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.resolve_source_metadata",
        resolve_metadata,
    )

    await activities.prepare(_workflow_input(run_id="run", definition_id="definition"))

    assert validations == 1
    persisted_report = prepare_updates[0]["admission_report"]
    assert isinstance(persisted_report, str)
    persisted_digest = prepare_updates[0]["admission_report_digest"]
    persisted_body_digest = prepare_updates[0]["admission_report_body_digest"]

    envelope = tmp_path / "envelope"
    envelope.mkdir()
    raw = json.dumps({"tasks": [], "conversion_failures": []}).encode()
    (envelope / "harbor-dataset-manifest.v1.json").write_bytes(raw)
    (envelope / "admission-report.v1.json").write_bytes(
        admission_report_from_document(json.loads(persisted_report)).report_bytes
    )
    curate_context = SimpleNamespace(
        envelope_root=envelope,
        source_root=catalog_root / "enterpriseops",
        source_tasks_path=PurePosixPath("tasks"),
        definition=persisted_definition,
        run=SimpleNamespace(
            source_published_at=None,
            admission_report=persisted_report,
            admission_report_digest=persisted_digest,
            admission_report_body_digest=persisted_body_digest,
        ),
    )

    async def load_curate_context(request: DatasetWorkflowInput):
        return curate_context

    async def record_curate_update(run_id: str, **values: object) -> None:
        pass

    def recurate(source_root, out_root, **kwargs):
        del source_root, kwargs
        candidate = _curated_fixture(Path(out_root))
        candidate.manifest_digest = _digest(raw)
        Path(out_root, "harbor-dataset-manifest.v1.json").write_bytes(raw)
        return candidate

    monkeypatch.setattr(activities, "_context", load_curate_context)
    monkeypatch.setattr(activities, "_update", record_curate_update)
    monkeypatch.setattr("ge_orchestrator.dataset_activities.curate_dataset", recurate)

    result = await activities.curate(
        _workflow_input(run_id="run", definition_id="definition")
    )

    assert result.manifest_digest == f"sha256:{hashlib.sha256(raw).hexdigest()}"
    # The whole point: curate did not run a second full-mode validation.
    assert validations == 1


async def test_curate_revalidates_when_the_persisted_report_body_is_tampered(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """255: a persisted report whose bytes disagree with its own body digest
    is never trusted, even though the (untouched) receipt digest still matches.
    """
    catalog_root = tmp_path / "catalog"
    definition, _ = _write_valid_catalog(catalog_root)
    authoritative = validate_dataset_admission(
        catalog_root, definition, mode="full", limits=ImportLimits()
    )
    tampered_document = json.loads(authoritative.report_bytes)
    tampered_document["decision"] = "blocked"
    tampered_report = (
        json.dumps(tampered_document, separators=(",", ":"), sort_keys=True).encode()
        + b"\n"
    )
    context = SimpleNamespace(
        envelope_root=tmp_path / "envelopes" / "run-id",
        source_root=catalog_root / "enterpriseops",
        source_tasks_path=PurePosixPath("tasks"),
        definition=SimpleNamespace(**definition.model_dump(mode="json")),
        run=SimpleNamespace(
            source_published_at=None,
            admission_report=tampered_report.decode("utf-8"),
            # Only the row's own bytes were altered -- the receipt digest is
            # untouched, so only a body-digest check can catch this.
            admission_report_digest=authoritative.receipt_digest,
            admission_report_body_digest=_digest(authoritative.report_bytes),
        ),
    )
    activities = DatasetActivities(
        settings=SimpleNamespace(dataset_catalog_root=catalog_root)  # type: ignore[arg-type]
    )
    validations = 0
    real_validate = validate_dataset_admission

    def counting_validate(*args: object, **kwargs: object):
        nonlocal validations
        validations += 1
        return real_validate(*args, **kwargs)

    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.validate_dataset_admission",
        counting_validate,
    )

    async def load_context(request: DatasetWorkflowInput):
        return context

    updates: list[dict[str, object]] = []

    async def record_update(run_id: str, **values: object) -> None:
        updates.append(values)

    def curate(source_root, out_root, **kwargs):
        del source_root, kwargs
        return _curated_fixture(Path(out_root))

    monkeypatch.setattr(activities, "_context", load_context)
    monkeypatch.setattr(activities, "_update", record_update)
    monkeypatch.setattr("ge_orchestrator.dataset_activities.curate_dataset", curate)

    await activities.curate(
        _workflow_input(run_id="run-id", definition_id="definition-id")
    )

    # A live full-mode validation ran despite the stale digest match, and it
    # persisted the correct ("pass") report in place of the tampered one.
    assert validations == 1
    stored = updates[0]["admission_report"]
    assert isinstance(stored, str)
    fresh_report = json.loads(stored)
    assert fresh_report["decision"] == "pass"
    assert updates[0]["admission_report_digest"] == authoritative.receipt_digest
    assert updates[0]["admission_report_body_digest"] == _digest(stored.encode())


async def test_prepare_reuses_a_persisted_report_on_a_retried_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """255: a retried `prepare` (Temporal re-invoking the same activity after
    a lost completion) reuses what a prior attempt already persisted.
    """
    definition, _ = _write_valid_catalog(tmp_path)
    authoritative = validate_dataset_admission(
        tmp_path, definition, mode="full", limits=ImportLimits()
    )
    context = SimpleNamespace(
        source_root=tmp_path / "enterpriseops",
        source_tasks_path=PurePosixPath("tasks"),
        definition=SimpleNamespace(**definition.model_dump(mode="json")),
        # As if a prior attempt's database write committed but Temporal
        # never received that attempt's completion, forcing a retry.
        run=SimpleNamespace(
            admission_report=authoritative.report_bytes.decode("utf-8"),
            admission_report_digest=authoritative.receipt_digest,
            admission_report_body_digest=_digest(authoritative.report_bytes),
            source_published_at=None,
        ),
    )
    activities = DatasetActivities(
        settings=SimpleNamespace(dataset_catalog_root=tmp_path)  # type: ignore[arg-type]
    )
    validations = 0
    real_validate = validate_dataset_admission

    def counting_validate(*args: object, **kwargs: object):
        nonlocal validations
        validations += 1
        return real_validate(*args, **kwargs)

    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.validate_dataset_admission",
        counting_validate,
    )
    updates: list[dict[str, object]] = []

    async def load_context(request: DatasetWorkflowInput):
        return context

    async def record_update(run_id: str, **values: object) -> None:
        updates.append(values)

    async def resolve_metadata(source_id: str, revision: str):
        return SimpleNamespace(published_at=None)

    monkeypatch.setattr(activities, "_context", load_context)
    monkeypatch.setattr(activities, "_update", record_update)
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.resolve_source_metadata",
        resolve_metadata,
    )

    total = await activities.prepare(
        _workflow_input(run_id="run", definition_id="definition")
    )

    assert total == definition.task_count
    # The retry reused the persisted report; it never re-hashed the tree.
    assert validations == 0
    # A cached retry neither re-validates nor re-sends the report.
    assert all("admission_report" not in values for values in updates)


async def test_curate_persists_a_fallback_validation_for_publish_to_reuse(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """255: a run with nothing cached (e.g. a pre-migration row) persists
    curate's fallback validation, so a later stage does not re-hash it too.
    """
    catalog_root = tmp_path / "catalog"
    definition, _ = _write_valid_catalog(catalog_root)
    activities = DatasetActivities(
        settings=SimpleNamespace(dataset_catalog_root=catalog_root)  # type: ignore[arg-type]
    )
    validations = 0
    real_validate = validate_dataset_admission

    def counting_validate(*args: object, **kwargs: object):
        nonlocal validations
        validations += 1
        return real_validate(*args, **kwargs)

    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.validate_dataset_admission",
        counting_validate,
    )
    run = SimpleNamespace(
        source_published_at=None,
        admission_report=None,
        admission_report_digest=None,
        admission_report_body_digest=None,
    )
    context = SimpleNamespace(
        envelope_root=tmp_path / "envelope",
        source_root=catalog_root / "enterpriseops",
        source_tasks_path=PurePosixPath("tasks"),
        definition=SimpleNamespace(**definition.model_dump(mode="json")),
        run=run,
    )

    async def load_context(request: DatasetWorkflowInput):
        return context

    async def record_update(run_id: str, **values: object) -> None:
        for name, value in values.items():
            setattr(run, name, value)

    def curate(source_root, out_root, **kwargs):
        del source_root, kwargs
        return _curated_fixture(Path(out_root))

    monkeypatch.setattr(activities, "_context", load_context)
    monkeypatch.setattr(activities, "_update", record_update)
    monkeypatch.setattr("ge_orchestrator.dataset_activities.curate_dataset", curate)

    await activities.curate(_workflow_input(run_id="run", definition_id="definition"))

    assert validations == 1
    assert run.admission_report is not None

    # A later stage's own `_load_admission_report` reuses what curate just
    # persisted, instead of validating the tree a second time.
    await activities._load_admission_report(context, "run")
    assert validations == 1


async def test_curate_rejects_replaced_complete_envelope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog_root = tmp_path / "catalog"
    definition, _ = _write_valid_catalog(catalog_root)
    report = validate_dataset_admission(catalog_root, definition, mode="full")
    envelope_root = tmp_path / "envelopes" / "run-id"
    envelope_root.mkdir(parents=True)
    approved = b'{"conversion_failures":[],"tasks":[]}\n'
    replacement = b'{"conversion_failures":[],"tasks":[{"source_task_id":"other"}]}\n'
    (envelope_root / "harbor-dataset-manifest.v1.json").write_bytes(replacement)
    (envelope_root / "admission-report.v1.json").write_bytes(report.report_bytes)
    context = SimpleNamespace(
        envelope_root=envelope_root,
        source_root=catalog_root / "enterpriseops",
        source_tasks_path=PurePosixPath("tasks"),
        definition=SimpleNamespace(**definition.model_dump(mode="json")),
        # Pre-cached, as `prepare` would leave it, so curate never needs to
        # persist a fallback validation and `forbidden_update` stays exact.
        run=SimpleNamespace(
            source_published_at=None,
            admission_report=report.report_bytes.decode("utf-8"),
            admission_report_digest=report.receipt_digest,
            admission_report_body_digest=_digest(report.report_bytes),
        ),
    )
    activities = DatasetActivities(
        settings=SimpleNamespace(  # type: ignore[arg-type]
            dataset_catalog_root=catalog_root
        )
    )

    async def load_context(request: DatasetWorkflowInput):
        return context

    async def forbidden_update(run_id: str, **values: object) -> None:
        raise AssertionError((run_id, values))

    def curate(source_root, out_root, **kwargs):
        del source_root, kwargs
        candidate = _curated_fixture(Path(out_root))
        candidate.manifest_digest = _digest(approved)
        Path(out_root, "harbor-dataset-manifest.v1.json").write_bytes(approved)
        return candidate

    monkeypatch.setattr(activities, "_context", load_context)
    monkeypatch.setattr(activities, "_update", forbidden_update)
    monkeypatch.setattr("ge_orchestrator.dataset_activities.curate_dataset", curate)

    with pytest.raises(ApplicationError) as caught:
        await activities.curate(
            _workflow_input(run_id="run-id", definition_id="definition-id")
        )

    assert caught.value.type == "admission_receipt:digest_mismatch"


async def test_curate_retains_exact_admission_report_before_atomic_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    definition, _ = _write_valid_catalog(tmp_path / "catalog")
    final_root = tmp_path / "envelopes" / "run-id"
    persisted = SimpleNamespace(**definition.model_dump(mode="json"))
    context = SimpleNamespace(
        source_root=tmp_path / "catalog" / "enterpriseops",
        source_tasks_path=PurePosixPath("tasks"),
        envelope_root=final_root,
        definition=persisted,
        run=SimpleNamespace(source_published_at=None),
    )
    activities = DatasetActivities(
        settings=SimpleNamespace(  # type: ignore[arg-type]
            dataset_catalog_root=tmp_path / "catalog"
        )
    )

    async def load_context(request: DatasetWorkflowInput):
        return context

    async def record_update(run_id: str, **values: object) -> None:
        del run_id, values

    def curate(source_root, out_root, **kwargs):
        del source_root, kwargs
        return _curated_fixture(Path(out_root))

    expected = validate_dataset_admission(
        tmp_path / "catalog", definition, mode="full"
    ).report_bytes
    real_rename = os.rename
    observed_report: list[bytes] = []

    def observe_rename(source: Path, destination: Path) -> None:
        observed_report.append(
            Path(source).joinpath("admission-report.v1.json").read_bytes()
        )
        real_rename(source, destination)

    monkeypatch.setattr(activities, "_context", load_context)
    monkeypatch.setattr(activities, "_update", record_update)
    monkeypatch.setattr("ge_orchestrator.dataset_activities.curate_dataset", curate)
    monkeypatch.setattr("ge_orchestrator.dataset_activities.os.rename", observe_rename)

    await activities.curate(
        _workflow_input(run_id="run-id", definition_id="definition-id")
    )

    assert observed_report == [expected]
    assert final_root.joinpath("admission-report.v1.json").read_bytes() == expected


async def test_force_add_curate_then_publish_retains_blocked_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog_root = tmp_path / "catalog"
    definition, _ = _write_valid_catalog(catalog_root)
    evidence = catalog_root / "enterpriseops/evidence/oracle.json"
    evidence.write_bytes(evidence.read_bytes() + b" ")
    envelope_root = tmp_path / "envelopes" / "run-id"
    context = SimpleNamespace(
        source_root=catalog_root / "enterpriseops",
        source_tasks_path=PurePosixPath("tasks"),
        envelope_root=envelope_root,
        definition=SimpleNamespace(**definition.model_dump(mode="json")),
        run=SimpleNamespace(
            force_add=True,
            source_published_at=None,
            manifest_digest=None,
            requested_by="admin",
            publication_dataset_id=None,
        ),
    )
    activities = DatasetActivities(
        settings=SimpleNamespace(dataset_catalog_root=catalog_root)  # type: ignore[arg-type]
    )
    publication_id = uuid4()

    async def load_context(request: DatasetWorkflowInput):
        return context

    async def record_update(run_id: str, **values: object) -> None:
        for name, value in values.items():
            setattr(context.run, name, value)

    def curate(source_root, out_root, **kwargs):
        del source_root, kwargs
        return _curated_fixture(Path(out_root))

    class Session:
        async def get(self, model: object, identity: object):
            del model, identity
            return SimpleNamespace(
                user_id="admin",
                role=Role.ADMIN,
                display_name="Admin",
            )

    @asynccontextmanager
    async def fake_session_scope(settings):
        del settings
        yield Session()

    class Importer:
        def __init__(self, **kwargs: object) -> None:
            del kwargs

        async def import_harbor_dataset(self, location, expected_digest: str):
            del location
            return SimpleNamespace(
                status="accepted",
                manifest_digest=expected_digest,
            )

    async def import_attempts(session, manifest_digest: str):
        del session, manifest_digest
        return [SimpleNamespace(dataset_id=publication_id)]

    monkeypatch.setattr(activities, "_context", load_context)
    monkeypatch.setattr(activities, "_update", record_update)
    monkeypatch.setattr("ge_orchestrator.dataset_activities.curate_dataset", curate)
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.session_scope", fake_session_scope
    )
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.get_settings", lambda: SimpleNamespace()
    )
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.build_object_storage",
        lambda settings: object(),
    )
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.PostgresDatasetPublisher",
        lambda **kwargs: SimpleNamespace(publish_reached=True),
    )
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.HarborDatasetImporter", Importer
    )
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.read_import_attempts", import_attempts
    )

    request = _workflow_input(run_id="run-id", definition_id="definition-id")
    await activities.curate(request)
    result = await activities.publish(request)

    retained = json.loads(
        envelope_root.joinpath("admission-report.v1.json").read_bytes()
    )
    assert retained["decision"] == "blocked"
    assert result.dataset_id == str(publication_id)


async def test_publish_admits_the_curated_manifest_of_a_large_dataset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog_root = tmp_path / "catalog"
    definition, _ = _write_valid_catalog(catalog_root)
    envelope_root = tmp_path / "envelopes" / "run-id"
    context = SimpleNamespace(
        source_root=catalog_root / "enterpriseops",
        source_tasks_path=PurePosixPath("tasks"),
        envelope_root=envelope_root,
        definition=SimpleNamespace(**definition.model_dump(mode="json")),
        run=SimpleNamespace(
            force_add=False,
            source_published_at=None,
            manifest_digest=None,
            requested_by="admin",
            publication_dataset_id=None,
        ),
    )
    activities = DatasetActivities(
        settings=SimpleNamespace(
            dataset_catalog_root=catalog_root, dataset_max_task_bytes=16 * 1024**3
        )  # type: ignore[arg-type]
    )
    limits: list[ImportLimits] = []
    curate_limits: list[ImportLimits] = []

    async def load_context(request: DatasetWorkflowInput):
        return context

    async def record_update(run_id: str, **values: object) -> None:
        for name, value in values.items():
            setattr(context.run, name, value)

    def curate(source_root, out_root, **kwargs):
        del source_root
        curate_limits.append(kwargs["limits"])
        return _curated_fixture(Path(out_root))

    class Session:
        async def get(self, model: object, identity: object):
            del model, identity
            return SimpleNamespace(user_id="admin", role=Role.ADMIN, display_name="A")

    @asynccontextmanager
    async def fake_session_scope(settings):
        del settings
        yield Session()

    class Importer:
        def __init__(self, **kwargs: object) -> None:
            limits.append(kwargs["limits"])  # type: ignore[arg-type]

        async def import_harbor_dataset(self, location, expected_digest: str):
            del location
            return SimpleNamespace(status="accepted", manifest_digest=expected_digest)

    async def import_attempts(session, manifest_digest: str):
        del session, manifest_digest
        return [SimpleNamespace(dataset_id=uuid4())]

    monkeypatch.setattr(activities, "_context", load_context)
    monkeypatch.setattr(activities, "_update", record_update)
    monkeypatch.setattr("ge_orchestrator.dataset_activities.curate_dataset", curate)
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.session_scope", fake_session_scope
    )
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.get_settings", lambda: SimpleNamespace()
    )
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.build_object_storage",
        lambda settings: object(),
    )
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.PostgresDatasetPublisher",
        lambda **kwargs: SimpleNamespace(publish_reached=True),
    )
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.HarborDatasetImporter", Importer
    )
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.read_import_attempts", import_attempts
    )
    request = _workflow_input(run_id="run-id", definition_id="definition-id")
    await activities.curate(request)
    context.definition.task_count = 35_855

    await activities.publish(request)

    # MetroLLM's and DACode's curated manifests run about 2 KiB per task.
    assert limits[0].max_manifest_bytes >= 35_855 * 2 * 1024
    # The hidden per-task byte setting reaches curation and the importer alike.
    assert curate_limits[0].max_task_bytes == 16 * 1024**3
    assert limits[0].max_task_bytes == 16 * 1024**3


async def test_publish_refusal_names_its_code_and_detail_in_the_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog_root = tmp_path / "catalog"
    definition, _ = _write_valid_catalog(catalog_root)
    context = SimpleNamespace(
        source_root=catalog_root / "enterpriseops",
        source_tasks_path=PurePosixPath("tasks"),
        envelope_root=tmp_path / "envelopes" / "run-id",
        definition=SimpleNamespace(**definition.model_dump(mode="json")),
        run=SimpleNamespace(
            force_add=False,
            source_published_at=None,
            manifest_digest=None,
            requested_by="admin",
            publication_dataset_id=None,
        ),
    )
    activities = DatasetActivities(
        settings=SimpleNamespace(dataset_catalog_root=catalog_root)  # type: ignore[arg-type]
    )

    async def load_context(request: DatasetWorkflowInput):
        """The fixture run, whatever the request."""
        return context

    async def record_update(run_id: str, **values: object) -> None:
        """Apply the activity's updates to the fixture run."""
        for name, value in values.items():
            setattr(context.run, name, value)

    def curate(source_root, out_root, **kwargs):
        """Curate the one-task fixture envelope."""
        return _curated_fixture(Path(out_root))

    class Session:
        """An admin principal lookup."""

        async def get(self, model: object, identity: object):
            """The requesting admin."""
            return SimpleNamespace(user_id="admin", role=Role.ADMIN, display_name="A")

    @asynccontextmanager
    async def fake_session_scope(settings):
        """A session that only answers the principal lookup."""
        yield Session()

    class Importer:
        """Refuses the way the importer reports an invalid manifest."""

        def __init__(self, **kwargs: object) -> None:
            """Accept the activity's importer wiring."""

        async def import_harbor_dataset(self, location, expected_digest: str):
            """The importer's refused report for a schema-invalid manifest."""
            return ImportReport(
                "refused",
                expected_digest,
                "ge.harbor-dataset-manifest/v1",
                None,
                0,
                0,
                (
                    ImportDiagnostic(
                        "manifest_schema_invalid",
                        "manifest",
                        "manifest",
                        "dataset import refused: manifest_schema_invalid",
                    ),
                ),
            )

    monkeypatch.setattr(activities, "_context", load_context)
    monkeypatch.setattr(activities, "_update", record_update)
    monkeypatch.setattr("ge_orchestrator.dataset_activities.curate_dataset", curate)
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.session_scope", fake_session_scope
    )
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.get_settings", lambda: SimpleNamespace()
    )
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.build_object_storage",
        lambda settings: object(),
    )
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.PostgresDatasetPublisher",
        lambda **kwargs: SimpleNamespace(publish_reached=True),
    )
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.HarborDatasetImporter", Importer
    )
    request = _workflow_input(run_id="run-id", definition_id="definition-id")
    await activities.curate(request)

    with pytest.raises(ApplicationError) as caught:
        await activities.publish(request)

    assert caught.value.type == "publication_refused"
    assert caught.value.non_retryable
    assert caught.value.message == (
        "manifest_schema_invalid: dataset import refused: manifest_schema_invalid"
    )


def test_atomic_curation_projects_metadata_and_rejects_unvalidated_task_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog_root = tmp_path / "catalog"
    definition, _ = _write_valid_catalog(catalog_root)
    report = validate_dataset_admission(catalog_root, definition, mode="full")
    final_root = tmp_path / "envelopes" / "run-id"
    context = SimpleNamespace(
        source_root=catalog_root / "enterpriseops",
        source_tasks_path=PurePosixPath("tasks"),
        envelope_root=final_root,
        definition=SimpleNamespace(**definition.model_dump(mode="json")),
        run=SimpleNamespace(source_published_at=None),
    )

    def curate(source_root, out_root, **kwargs):
        del source_root
        assert kwargs["product_metadata"] == {
            "title": "EnterpriseOps",
            "summary": "Browser-based service-management tasks.",
            "domain": None,
            "category": "service-management",
        }
        assert kwargs["source_published_at"] == datetime(2025, 4, 1, tzinfo=UTC)
        envelope = _curated_fixture(Path(out_root))
        envelope.entries = {
            "tasks/incident-1": (
                LayerEntry(path="instruction.md", digest="sha256:" + "0" * 64),
            )
        }
        return envelope

    monkeypatch.setattr("ge_orchestrator.dataset_activities.curate_dataset", curate)

    with pytest.raises(CurationRefused, match="task tree"):
        _curate_atomically(context, report)

    assert not final_root.exists()


def test_approved_source_published_at_rejects_datetime_spelling(tmp_path: Path) -> None:
    catalog_root = tmp_path / "catalog"
    definition, _ = _write_valid_catalog(catalog_root)
    report = validate_dataset_admission(catalog_root, definition, mode="full")
    assert report.product_metadata is not None
    report = replace(
        report,
        product_metadata=replace(
            report.product_metadata,
            source_publication_date="2025-04-01T00:00:00Z",
        ),
    )

    with pytest.raises(CurationRefused) as caught:
        _approved_source_published_at(report, None)

    assert caught.value.code == "metadata:source_date_missing"


def test_waived_source_date_keeps_the_resolved_upstream_date(tmp_path: Path) -> None:
    """A receipt that waives the date does not discard the upstream-resolved one."""
    catalog_root = tmp_path / "catalog"
    definition, _ = _write_valid_catalog(catalog_root)
    report = validate_dataset_admission(catalog_root, definition, mode="full")
    assert report.product_metadata is not None
    report = replace(
        report,
        product_metadata=replace(report.product_metadata, source_publication_date=None),
    )
    resolved = datetime(2024, 12, 21, tzinfo=UTC)

    assert _approved_source_published_at(report, resolved) == resolved
    assert _approved_source_published_at(report, None) is None


def test_atomic_curation_rejects_changed_source_manifest_with_same_task_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog_root = tmp_path / "catalog"
    definition, _ = _write_valid_catalog(catalog_root)
    report = validate_dataset_admission(catalog_root, definition, mode="full")
    final_root = tmp_path / "envelopes" / "run-id"
    context = SimpleNamespace(
        source_root=catalog_root / "enterpriseops",
        source_tasks_path=PurePosixPath("tasks"),
        envelope_root=final_root,
        definition=SimpleNamespace(**definition.model_dump(mode="json")),
        run=SimpleNamespace(source_published_at=None),
    )

    def curate(source_root, out_root, **kwargs):
        del source_root, kwargs
        envelope = _curated_fixture(Path(out_root))
        envelope.manifest.dataset.source_revision.value = "0" * 64
        return envelope

    monkeypatch.setattr("ge_orchestrator.dataset_activities.curate_dataset", curate)

    with pytest.raises(CurationRefused) as caught:
        _curate_atomically(context, report)

    assert caught.value.code == "admission_receipt:digest_mismatch"
    assert "dataset manifest" in str(caught.value)
    assert not final_root.exists()


@pytest.mark.parametrize(
    "report_variant",
    [
        "missing",
        "invalid-json",
        "blocked",
        "wrong-digest",
        "noncanonical",
        "symlink",
    ],
)
async def test_curate_refuses_untrusted_retained_admission_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    report_variant: str,
) -> None:
    catalog_root = tmp_path / "catalog"
    definition, _ = _write_valid_catalog(catalog_root)
    authoritative = validate_dataset_admission(
        catalog_root,
        definition,
        mode="full",
        limits=ImportLimits(),
    )
    envelope = tmp_path / "envelope"
    envelope.mkdir()
    manifest = json.dumps({"tasks": [], "conversion_failures": []}).encode()
    (envelope / "harbor-dataset-manifest.v1.json").write_bytes(manifest)
    document = json.loads(authoritative.report_bytes)
    if report_variant == "invalid-json":
        report_bytes = b"{"
    elif report_variant == "blocked":
        document["decision"] = "blocked"
        report_bytes = (
            json.dumps(document, separators=(",", ":"), sort_keys=True).encode() + b"\n"
        )
    elif report_variant == "wrong-digest":
        document["receipt_digest"] = "sha256:" + "0" * 64
        report_bytes = (
            json.dumps(document, separators=(",", ":"), sort_keys=True).encode() + b"\n"
        )
    elif report_variant == "noncanonical":
        report_bytes = json.dumps(document, sort_keys=True).encode() + b"\n"
    else:
        report_bytes = None
    if report_variant == "symlink":
        external_report = tmp_path / "caller-controlled-report.json"
        external_report.write_bytes(authoritative.report_bytes)
        (envelope / "admission-report.v1.json").symlink_to(external_report)
    elif report_bytes is not None:
        (envelope / "admission-report.v1.json").write_bytes(report_bytes)
    persisted = SimpleNamespace(**definition.model_dump(mode="json"))
    context = SimpleNamespace(
        envelope_root=envelope,
        source_root=catalog_root / "enterpriseops",
        source_tasks_path=PurePosixPath("tasks"),
        definition=persisted,
        # Pre-cached, as `prepare` would leave it, so this untrusted-retained-
        # report failure never reaches a fallback validation's own persist.
        run=SimpleNamespace(
            source_published_at=None,
            admission_report=authoritative.report_bytes.decode("utf-8"),
            admission_report_digest=authoritative.receipt_digest,
            admission_report_body_digest=_digest(authoritative.report_bytes),
        ),
    )
    activities = DatasetActivities(
        settings=SimpleNamespace(  # type: ignore[arg-type]
            dataset_catalog_root=catalog_root
        )
    )
    updates: list[dict[str, object]] = []

    async def load_context(request: DatasetWorkflowInput):
        return context

    async def record_update(run_id: str, **values: object) -> None:
        updates.append(values)

    monkeypatch.setattr(activities, "_context", load_context)
    monkeypatch.setattr(activities, "_update", record_update)

    with pytest.raises(ApplicationError) as caught:
        await activities.curate(
            _workflow_input(run_id="run", definition_id="definition")
        )

    assert caught.value.type == "admission_receipt:digest_mismatch"
    assert caught.value.message == "admission_receipt:digest_mismatch"
    assert caught.value.non_retryable is True
    assert updates == []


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
        _workflow_input(run_id="run", definition_id="definition")
    )

    assert total == 14
    assert updates == [{"stage": "convert"}]


async def test_curate_reconciles_manifest_identity_when_resuming_an_envelope(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog_root = tmp_path / "catalog"
    definition, _ = _write_valid_catalog(catalog_root)
    report = validate_dataset_admission(
        catalog_root,
        definition,
        mode="full",
        limits=ImportLimits(),
    )
    envelope = tmp_path / "envelope"
    envelope.mkdir()
    raw = json.dumps(
        {"tasks": [{"source_task_id": "one"}], "conversion_failures": []},
        separators=(",", ":"),
    ).encode()
    (envelope / "harbor-dataset-manifest.v1.json").write_bytes(raw)
    (envelope / "admission-report.v1.json").write_bytes(report.report_bytes)
    context = SimpleNamespace(
        envelope_root=envelope,
        source_root=catalog_root / "enterpriseops",
        source_tasks_path=PurePosixPath("tasks"),
        definition=SimpleNamespace(**definition.model_dump(mode="json")),
        # Pre-cached, as `prepare` would leave it, so this exact-updates
        # assertion isn't disturbed by a fallback validation's own persist.
        run=SimpleNamespace(
            source_published_at=None,
            admission_report=report.report_bytes.decode("utf-8"),
            admission_report_digest=report.receipt_digest,
            admission_report_body_digest=_digest(report.report_bytes),
        ),
    )
    activities = DatasetActivities(
        settings=SimpleNamespace(  # type: ignore[arg-type]
            dataset_catalog_root=catalog_root,
            dataset_max_task_bytes=16 * 1024**3,
        )
    )
    updates: list[dict[str, object]] = []

    async def load_context(request: DatasetWorkflowInput):
        return context

    async def record_update(run_id: str, **values: object) -> None:
        updates.append(values)

    monkeypatch.setattr(activities, "_context", load_context)
    monkeypatch.setattr(activities, "_update", record_update)

    resumed_limits: list[ImportLimits] = []

    def recurate(source_root, out_root, **kwargs):
        del source_root
        resumed_limits.append(kwargs["limits"])
        candidate = _curated_fixture(Path(out_root))
        candidate.manifest_digest = _digest(raw)
        Path(out_root, "harbor-dataset-manifest.v1.json").write_bytes(raw)
        return candidate

    monkeypatch.setattr("ge_orchestrator.dataset_activities.curate_dataset", recurate)

    result = await activities.curate(
        _workflow_input(run_id="run", definition_id="definition")
    )

    # The resume path re-curates under the same hidden per-task byte limit.
    assert resumed_limits[0].max_task_bytes == 16 * 1024**3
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
    catalog_root = tmp_path / "catalog"
    definition, _ = _write_valid_catalog(catalog_root)
    final_root = tmp_path / "envelopes" / "run-id"
    context = SimpleNamespace(
        source_root=catalog_root / "enterpriseops",
        source_tasks_path=PurePosixPath("tasks"),
        envelope_root=final_root,
        definition=SimpleNamespace(**definition.model_dump(mode="json")),
        run=SimpleNamespace(source_published_at=None),
    )
    activities = DatasetActivities(
        settings=SimpleNamespace(  # type: ignore[arg-type]
            dataset_catalog_root=catalog_root
        )
    )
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
        product_metadata,
        **kwargs,
    ):
        del (
            source_root,
            source_tasks_path,
            source_published_at,
            product_metadata,
            kwargs,
        )
        assert source_upstream == (
            "https://huggingface.co/datasets/ServiceNow/BrowserGym"
        )
        output = Path(out_root)
        output_roots.append(output)
        output.mkdir(parents=True)
        if len(output_roots) == 1:
            (output / "partial-object").write_bytes(b"partial")
            raise OSError("transient storage interruption")
        return _curated_fixture(output)

    monkeypatch.setattr(activities, "_context", load_context)
    monkeypatch.setattr(activities, "_update", record_update)
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.curate_dataset", fail_then_succeed
    )
    request = _workflow_input(run_id="run-id", definition_id="definition-id")

    with pytest.raises(OSError, match="transient storage interruption"):
        await activities.curate(request)

    assert not final_root.exists()

    result = await activities.curate(request)

    assert result.task_total == 1
    assert final_root.joinpath("harbor-dataset-manifest.v1.json").is_file()
    assert final_root.joinpath("admission-report.v1.json").is_file()
    assert len(set(output_roots)) == 2
    assert not output_roots[0].exists()
    assert final_root not in output_roots
    assert updates[-1]["stage"] == "curate"


async def test_curate_cleans_up_an_interrupted_report_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog_root = tmp_path / "catalog"
    definition, _ = _write_valid_catalog(catalog_root)
    final_root = tmp_path / "envelopes" / "run-id"
    attempts = final_root.parent.glob(".run-id.curating-*")
    context = SimpleNamespace(
        source_root=catalog_root / "enterpriseops",
        source_tasks_path=PurePosixPath("tasks"),
        envelope_root=final_root,
        definition=SimpleNamespace(**definition.model_dump(mode="json")),
        run=SimpleNamespace(source_published_at=None),
    )
    activities = DatasetActivities(
        settings=SimpleNamespace(  # type: ignore[arg-type]
            dataset_catalog_root=catalog_root
        )
    )

    async def load_context(request: DatasetWorkflowInput):
        return context

    async def record_update(run_id: str, **values: object) -> None:
        del run_id, values

    def curate(source_root, out_root, **kwargs):
        del source_root, kwargs
        return _curated_fixture(Path(out_root))

    monkeypatch.setattr(activities, "_context", load_context)
    monkeypatch.setattr(activities, "_update", record_update)
    monkeypatch.setattr("ge_orchestrator.dataset_activities.curate_dataset", curate)

    real_write = os.write
    writes = 0

    def interrupted_write(fd: int, data: bytes) -> int:
        nonlocal writes
        writes += 1
        if writes == 1:
            return real_write(fd, data[: len(data) // 2])
        raise OSError("interrupted report write")

    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.os.write", interrupted_write
    )

    with pytest.raises(OSError, match="interrupted report write"):
        await activities.curate(
            _workflow_input(run_id="run-id", definition_id="definition-id")
        )

    assert not list(attempts)
    assert not final_root.exists()


async def test_publish_refuses_a_run_without_a_curated_manifest() -> None:
    activities = DatasetActivities()
    context = SimpleNamespace(run=SimpleNamespace(manifest_digest=None))

    with pytest.raises(ApplicationError) as caught:
        await activities._publish_once(context, "run")  # type: ignore[arg-type]

    assert caught.value.type == "pipeline_manifest_missing"


@pytest.mark.parametrize(
    ("report_variant", "expected_code"),
    [
        ("missing", "admission_receipt:digest_mismatch"),
        ("invalid-json", "admission_receipt:digest_mismatch"),
        ("wrong-digest", "admission_receipt:digest_mismatch"),
        ("mutated-evidence", "execution_evidence:nop_incomplete"),
    ],
)
@pytest.mark.parametrize("activity_name", ["publish", "replay"])
async def test_publish_and_replay_revalidate_retained_admission_before_import(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    report_variant: str,
    expected_code: str,
    activity_name: str,
) -> None:
    catalog_root = tmp_path / "catalog"
    definition, _ = _write_valid_catalog(catalog_root)
    authoritative = validate_dataset_admission(
        catalog_root,
        definition,
        mode="full",
        limits=ImportLimits(),
    )
    envelope = tmp_path / "envelope"
    envelope.mkdir()
    if report_variant == "invalid-json":
        report_bytes = b"{"
    elif report_variant == "wrong-digest":
        document = json.loads(authoritative.report_bytes)
        document["receipt_digest"] = "sha256:" + "0" * 64
        report_bytes = (
            json.dumps(document, separators=(",", ":"), sort_keys=True).encode() + b"\n"
        )
    elif report_variant == "missing":
        report_bytes = None
    else:
        report_bytes = authoritative.report_bytes
        evidence = catalog_root / "enterpriseops/evidence/nop.json"
        evidence.write_bytes(evidence.read_bytes() + b" ")
    if report_bytes is not None:
        (envelope / "admission-report.v1.json").write_bytes(report_bytes)
    context = SimpleNamespace(
        definition=SimpleNamespace(**definition.model_dump(mode="json")),
        envelope_root=envelope,
        run=SimpleNamespace(
            manifest_digest="sha256:" + "a" * 64,
            publication_dataset_id=None,
        ),
    )
    activities = DatasetActivities(
        settings=SimpleNamespace(  # type: ignore[arg-type]
            dataset_catalog_root=catalog_root
        )
    )

    async def load_context(request: DatasetWorkflowInput):
        return context

    async def record_update(run_id: str, **values: object) -> None:
        del run_id, values

    monkeypatch.setattr(activities, "_context", load_context)
    monkeypatch.setattr(activities, "_update", record_update)

    with pytest.raises(ApplicationError) as caught:
        await getattr(activities, activity_name)(
            _workflow_input(run_id="run", definition_id="definition")
        )

    assert caught.value.type == expected_code
    # A fresh full admission names the finding; a retained report gives its code.
    named = (
        _FIRST_FINDING_DETAIL[expected_code]
        if report_variant == "mutated-evidence"
        else expected_code
    )
    assert caught.value.message == named
    assert caught.value.non_retryable is True


async def test_curate_revalidates_when_the_persisted_report_is_another_receipts(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """255: a self-consistent body copied from another receipt (its own body
    digest matches) is refused because its embedded receipt digest is not ours.
    """
    catalog_root = tmp_path / "catalog"
    definition, _ = _write_valid_catalog(catalog_root)
    authoritative = validate_dataset_admission(
        catalog_root, definition, mode="full", limits=ImportLimits()
    )
    foreign_document = json.loads(authoritative.report_bytes)
    foreign_document["receipt_digest"] = "sha256:" + "e" * 64
    foreign_report = (
        json.dumps(foreign_document, separators=(",", ":"), sort_keys=True).encode()
        + b"\n"
    )
    context = SimpleNamespace(
        envelope_root=tmp_path / "envelopes" / "run-id",
        source_root=catalog_root / "enterpriseops",
        source_tasks_path=PurePosixPath("tasks"),
        definition=SimpleNamespace(**definition.model_dump(mode="json")),
        run=SimpleNamespace(
            source_published_at=None,
            admission_report=foreign_report.decode("utf-8"),
            # Pinned digest still matches the definition and the body digest
            # matches the copied body: only the embedded digest gives it away.
            admission_report_digest=authoritative.receipt_digest,
            admission_report_body_digest=_digest(foreign_report),
        ),
    )
    activities = DatasetActivities(
        settings=SimpleNamespace(dataset_catalog_root=catalog_root)  # type: ignore[arg-type]
    )
    validations = 0
    real_validate = validate_dataset_admission

    def counting_validate(*args: object, **kwargs: object):
        nonlocal validations
        validations += 1
        return real_validate(*args, **kwargs)

    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.validate_dataset_admission",
        counting_validate,
    )

    async def load_context(request: DatasetWorkflowInput):
        return context

    updates: list[dict[str, object]] = []

    async def record_update(run_id: str, **values: object) -> None:
        updates.append(values)

    def curate(source_root, out_root, **kwargs):
        del source_root, kwargs
        return _curated_fixture(Path(out_root))

    monkeypatch.setattr(activities, "_context", load_context)
    monkeypatch.setattr(activities, "_update", record_update)
    monkeypatch.setattr("ge_orchestrator.dataset_activities.curate_dataset", curate)

    await activities.curate(
        _workflow_input(run_id="run-id", definition_id="definition-id")
    )

    assert validations == 1
    stored = updates[0]["admission_report"]
    assert isinstance(stored, str)
    assert json.loads(stored)["receipt_digest"] == authoritative.receipt_digest


async def test_curate_revalidates_when_a_cached_license_path_is_foreign(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """255: a cached report whose license path is outside this dataset root is
    corrupt for this definition, so curate re-validates instead of crashing later.
    """
    catalog_root = tmp_path / "catalog"
    definition, _ = _write_valid_catalog(catalog_root)
    authoritative = validate_dataset_admission(
        catalog_root, definition, mode="full", limits=ImportLimits()
    )
    foreign_document = json.loads(authoritative.report_bytes)
    foreign_document["license_evidence"] = [
        {"path": "other/LICENSE", "digest": "sha256:" + "a" * 64}
    ]
    foreign_report = (
        json.dumps(foreign_document, separators=(",", ":"), sort_keys=True).encode()
        + b"\n"
    )
    context = SimpleNamespace(
        envelope_root=tmp_path / "envelopes" / "run-id",
        source_root=catalog_root / "enterpriseops",
        source_tasks_path=PurePosixPath("tasks"),
        definition=SimpleNamespace(**definition.model_dump(mode="json")),
        run=SimpleNamespace(
            source_published_at=None,
            admission_report=foreign_report.decode("utf-8"),
            admission_report_digest=authoritative.receipt_digest,
            admission_report_body_digest=_digest(foreign_report),
        ),
    )
    activities = DatasetActivities(
        settings=SimpleNamespace(dataset_catalog_root=catalog_root)  # type: ignore[arg-type]
    )
    validations = 0
    real_validate = validate_dataset_admission

    def counting_validate(*args: object, **kwargs: object):
        nonlocal validations
        validations += 1
        return real_validate(*args, **kwargs)

    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.validate_dataset_admission",
        counting_validate,
    )

    async def load_context(request: DatasetWorkflowInput):
        return context

    updates: list[dict[str, object]] = []

    async def record_update(run_id: str, **values: object) -> None:
        updates.append(values)

    def curate(source_root, out_root, **kwargs):
        del source_root, kwargs
        return _curated_fixture(Path(out_root))

    monkeypatch.setattr(activities, "_context", load_context)
    monkeypatch.setattr(activities, "_update", record_update)
    monkeypatch.setattr("ge_orchestrator.dataset_activities.curate_dataset", curate)

    await activities.curate(
        _workflow_input(run_id="run-id", definition_id="definition-id")
    )

    assert validations == 1


async def test_prepare_persists_a_fresh_report_before_anything_else(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """255: the report is persisted the moment validation returns, so a worker
    lost before the stage update never costs the retry a second full validation.
    """
    catalog_root = tmp_path / "catalog"
    definition, _ = _write_valid_catalog(catalog_root)
    context = SimpleNamespace(
        envelope_root=tmp_path / "envelopes" / "run",
        source_root=catalog_root / "enterpriseops",
        source_tasks_path=PurePosixPath("tasks"),
        definition=SimpleNamespace(**definition.model_dump(mode="json")),
        run=SimpleNamespace(
            source_published_at=None,
            admission_report=None,
            admission_report_digest=None,
            admission_report_body_digest=None,
        ),
    )
    activities = DatasetActivities(
        settings=SimpleNamespace(dataset_catalog_root=catalog_root)  # type: ignore[arg-type]
    )
    updates: list[dict[str, object]] = []

    async def load_context(request: DatasetWorkflowInput):
        return context

    async def record_update(run_id: str, **values: object) -> None:
        updates.append(values)

    async def resolve_metadata(source_id: str, revision: str):
        return SimpleNamespace(published_at=None)

    monkeypatch.setattr(activities, "_context", load_context)
    monkeypatch.setattr(activities, "_update", record_update)
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.resolve_source_metadata",
        resolve_metadata,
    )

    await activities.prepare(_workflow_input(run_id="run", definition_id="definition"))

    assert set(updates[0]) == {
        "admission_report",
        "admission_report_digest",
        "admission_report_body_digest",
    }
    assert "stage" in updates[1]
    # The stage update no longer re-sends the (possibly multi-megabyte) report.
    assert "admission_report" not in updates[1]


def _cached_run_context(tmp_path, definition, catalog_root, report_bytes: bytes):
    """A curate context whose run row caches `report_bytes` consistently."""
    from ge_api.services.dataset_admission import validate_dataset_admission as _v

    authoritative = _v(catalog_root, definition, mode="full", limits=ImportLimits())
    return SimpleNamespace(
        envelope_root=tmp_path / "envelopes" / "run-id",
        source_root=catalog_root / "enterpriseops",
        source_tasks_path=PurePosixPath("tasks"),
        definition=SimpleNamespace(**definition.model_dump(mode="json")),
        run=SimpleNamespace(
            source_published_at=None,
            admission_report=report_bytes.decode("utf-8"),
            admission_report_digest=authoritative.receipt_digest,
            admission_report_body_digest=_digest(report_bytes),
        ),
    )


async def _curate_counting_validations(activities, context, monkeypatch) -> int:
    validations = 0
    real_validate = validate_dataset_admission

    def counting_validate(*args: object, **kwargs: object):
        nonlocal validations
        validations += 1
        return real_validate(*args, **kwargs)

    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.validate_dataset_admission",
        counting_validate,
    )

    async def load_context(request: DatasetWorkflowInput):
        return context

    async def record_update(run_id: str, **values: object) -> None:
        pass

    def curate(source_root, out_root, **kwargs):
        del source_root, kwargs
        return _curated_fixture(Path(out_root))

    monkeypatch.setattr(activities, "_context", load_context)
    monkeypatch.setattr(activities, "_update", record_update)
    monkeypatch.setattr("ge_orchestrator.dataset_activities.curate_dataset", curate)
    await activities.curate(
        _workflow_input(run_id="run-id", definition_id="definition-id")
    )
    return validations


def _edited_report(catalog_root, definition, edit) -> bytes:
    authoritative = validate_dataset_admission(
        catalog_root, definition, mode="full", limits=ImportLimits()
    )
    document = json.loads(authoritative.report_bytes)
    edit(document)
    return json.dumps(document, separators=(",", ":"), sort_keys=True).encode() + b"\n"


async def test_curate_revalidates_when_a_cached_report_has_an_empty_title(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog_root = tmp_path / "catalog"
    definition, _ = _write_valid_catalog(catalog_root)

    def blank_title(document):
        document["product_metadata"]["title"] = "   "

    report = _edited_report(catalog_root, definition, blank_title)
    context = _cached_run_context(tmp_path, definition, catalog_root, report)
    activities = DatasetActivities(
        settings=SimpleNamespace(dataset_catalog_root=catalog_root)  # type: ignore[arg-type]
    )

    assert await _curate_counting_validations(activities, context, monkeypatch) == 1


async def test_curate_revalidates_when_a_cached_pass_report_has_no_metadata(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A self-consistent pass report that omits product_metadata loads as
    metadata=None; reusing it would hand curation source-derived metadata."""
    catalog_root = tmp_path / "catalog"
    definition, _ = _write_valid_catalog(catalog_root)

    def drop_metadata(document):
        document.pop("product_metadata", None)

    report = _edited_report(catalog_root, definition, drop_metadata)
    context = _cached_run_context(tmp_path, definition, catalog_root, report)
    activities = DatasetActivities(
        settings=SimpleNamespace(dataset_catalog_root=catalog_root)  # type: ignore[arg-type]
    )

    assert await _curate_counting_validations(activities, context, monkeypatch) == 1


async def test_curate_revalidates_when_a_cached_license_path_is_nested(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog_root = tmp_path / "catalog"
    definition, _ = _write_valid_catalog(catalog_root)

    def nest_license(document):
        document["license_evidence"] = [
            {"path": "enterpriseops/nested/LICENSE", "digest": "sha256:" + "a" * 64}
        ]

    report = _edited_report(catalog_root, definition, nest_license)
    context = _cached_run_context(tmp_path, definition, catalog_root, report)
    activities = DatasetActivities(
        settings=SimpleNamespace(dataset_catalog_root=catalog_root)  # type: ignore[arg-type]
    )

    assert await _curate_counting_validations(activities, context, monkeypatch) == 1


async def test_context_refuses_a_dev_requester_when_identities_are_real(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Second review P1: a dev-requested run would classify on the owner's key."""
    from ge_core.config import Settings

    definition, _ = _write_valid_catalog(tmp_path / "catalog")
    definition_id, run_id = uuid4(), uuid4()
    definition_row = SimpleNamespace(
        **definition.model_dump(mode="python"), definition_id=definition_id, active=True
    )
    run = SimpleNamespace(
        run_id=run_id, definition_id=definition_id, requested_by="dev"
    )

    class Session:
        async def get(self, model: object, identity: object):
            name = getattr(model, "__name__", "")
            if name == "DatasetPipelineDefinition":
                return definition_row
            if name == "DatasetPipelineRun":
                return run
            if name == "User":
                return SimpleNamespace(user_id="dev", role=Role.DEV)
            raise AssertionError((model, identity))

        def expunge(self, value: object) -> None:
            raise _ReachedExpunge(value)

    @asynccontextmanager
    async def fake_session_scope(settings):
        del settings
        yield Session()

    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.session_scope", fake_session_scope
    )
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.get_settings",
        lambda: Settings(
            _env_file=None, environment_name="dev-hosted", identity={"backend": "oidc"}
        ),
    )
    activities = DatasetActivities(
        settings=SimpleNamespace(  # type: ignore[arg-type]
            dataset_catalog_root=tmp_path / "catalog",
            dataset_envelope_root=tmp_path / "envelopes",
        )
    )
    request = _workflow_input(
        run_id=str(run_id),
        definition_id=str(definition_id),
        definition=definition.model_dump(mode="json"),
    )

    with pytest.raises(ApplicationError) as caught:
        await activities._context(request)

    assert caught.value.type == "dataset_requester_not_owner"
    assert caught.value.non_retryable is True


def _heartbeat_context(tmp_path: Path):
    """A curate context over a valid catalog, plus its envelope paths."""
    catalog_root = tmp_path / "catalog"
    definition, _ = _write_valid_catalog(catalog_root)
    final_root = tmp_path / "envelopes" / "run-id"
    context = SimpleNamespace(
        source_root=catalog_root / "enterpriseops",
        source_tasks_path=PurePosixPath("tasks"),
        envelope_root=final_root,
        definition=SimpleNamespace(**definition.model_dump(mode="json")),
        run=SimpleNamespace(source_published_at=None),
        pipeline=definition,
    )
    activities = DatasetActivities(
        settings=SimpleNamespace(  # type: ignore[arg-type]
            dataset_catalog_root=catalog_root
        )
    )
    return activities, context, final_root


async def test_activity_heartbeats_while_blocking_thread_work_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Heartbeats keep flowing during `to_thread` work and stop with the activity."""
    activities, context, _ = _heartbeat_context(tmp_path)
    beats: list[int] = []

    async def load_context(request: DatasetWorkflowInput):
        """Return the fixed context."""
        return context

    async def record_update(run_id: str, **values: object) -> None:
        """Discard the run update."""
        del run_id, values

    def slow_curate(source_root, out_root, **kwargs):
        """Block a worker thread, as a long copy does."""
        del source_root, kwargs
        time.sleep(0.3)
        return _curated_fixture(Path(out_root))

    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities._HEARTBEAT_INTERVAL",
        timedelta(milliseconds=20),
    )
    monkeypatch.setattr(activity, "in_activity", lambda: True)
    monkeypatch.setattr(activity, "heartbeat", lambda *details: beats.append(1))
    monkeypatch.setattr(activities, "_context", load_context)
    monkeypatch.setattr(activities, "_update", record_update)
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.curate_dataset", slow_curate
    )

    await activities.curate(_workflow_input(run_id="run-id", definition_id="d"))

    assert len(beats) >= 5
    # The 20 ms above is test-only: the real interval must stay far inside the timeout.
    assert 5 * _PRODUCTION_INTERVAL <= _HEARTBEAT_TIMEOUT
    settled = len(beats)
    await asyncio.sleep(0.1)
    assert len(beats) == settled


async def test_curate_sweeps_only_work_dirs_too_old_to_be_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A SIGKILLed attempt's dir goes after a day; a recent one may be live."""
    activities, context, final_root = _heartbeat_context(tmp_path)
    final_root.parent.mkdir(parents=True)
    now = int(time.time())
    dead = final_root.with_name(f".run-id.curating-{now - 3 * 86400}-deadbeef")
    maybe_live = final_root.with_name(f".run-id.curating-{now - 60}-cafe0001")
    other_run = final_root.with_name(
        f".other-run.revalidating-{now - 3 * 86400}-ab12cd34"
    )
    other_run.mkdir()
    orphan_marker = final_root.with_name(f".gone.curating-{now - 900}-0a0a0a0a.alive")
    orphan_marker.touch()
    os.utime(orphan_marker, (now - 900, now - 900))
    legacy_dead = final_root.with_name(".legacy-run.curating")
    legacy_recent = final_root.with_name(".legacy-run.revalidating")
    for legacy in (legacy_dead, legacy_recent):
        legacy.mkdir()
    os.utime(legacy_dead, (now - 3 * 86400, now - 3 * 86400))
    for leftover in (dead, maybe_live):
        (leftover / "tasks").mkdir(parents=True)
        (leftover / "tasks" / "half-copied").write_bytes(b"x")

    async def load_context(request: DatasetWorkflowInput):
        """Return the fixed context."""
        return context

    async def record_update(run_id: str, **values: object) -> None:
        """Discard the run update."""
        del run_id, values

    def curate(source_root, out_root, **kwargs):
        """Build the fixture envelope at the attempt root."""
        del source_root, kwargs
        return _curated_fixture(Path(out_root))

    monkeypatch.setattr(activities, "_context", load_context)
    monkeypatch.setattr(activities, "_update", record_update)
    monkeypatch.setattr("ge_orchestrator.dataset_activities.curate_dataset", curate)

    await activities.curate(_workflow_input(run_id="run-id", definition_id="d"))

    assert final_root.joinpath("harbor-dataset-manifest.v1.json").is_file()
    assert not dead.exists()
    assert not other_run.exists()
    assert not orphan_marker.exists()
    assert not legacy_dead.exists()
    assert legacy_recent.exists()
    assert maybe_live.joinpath("tasks", "half-copied").is_file()


async def test_overlapping_curation_attempts_leave_one_correct_envelope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A late attempt neither deletes the finished one's dir nor clobbers its result."""
    _, context, final_root = _heartbeat_context(tmp_path)
    catalog_root = tmp_path / "catalog"
    report = validate_dataset_admission(catalog_root, context.pipeline, mode="full")
    first_started = threading.Event()
    release_first = threading.Event()
    seen: list[Path] = []

    def curate(source_root, out_root, **kwargs):
        """Hold the first attempt open while the second one runs to completion."""
        del source_root, kwargs
        seen.append(Path(out_root))
        envelope = _curated_fixture(Path(out_root))
        if len(seen) == 1:
            first_started.set()
            assert release_first.wait(timeout=30)
        return envelope

    monkeypatch.setattr("ge_orchestrator.dataset_activities.curate_dataset", curate)
    first = asyncio.create_task(asyncio.to_thread(_curate_atomically, context, report))
    await asyncio.to_thread(first_started.wait, 30)

    second = await asyncio.to_thread(_curate_atomically, context, report)

    assert seen[0].is_dir()  # the second attempt did not delete the first's dir
    assert final_root.joinpath("harbor-dataset-manifest.v1.json").is_file()
    release_first.set()
    late = await first
    assert late.root == second.root == final_root
    assert final_root.joinpath("admission-report.v1.json").is_file()
    assert not list(final_root.parent.glob(".run-id.curating-*"))
    assert len(seen) == 2


async def test_cancelled_attempt_installs_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An attempt whose activity was cancelled drops its work instead of publishing."""
    _, context, final_root = _heartbeat_context(tmp_path)
    report = validate_dataset_admission(
        tmp_path / "catalog", context.pipeline, mode="full"
    )
    cancelled = threading.Event()
    cancelled.set()
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.curate_dataset",
        lambda source_root, out_root, **kwargs: _curated_fixture(Path(out_root)),
    )
    token = _ATTEMPT_CANCELLED.set(cancelled)
    try:
        with pytest.raises(RuntimeError, match="cancelled"):
            _curate_atomically(context, report)
    finally:
        _ATTEMPT_CANCELLED.reset(token)

    assert not final_root.exists()
    assert not list(final_root.parent.glob(".run-id.curating-*"))


async def test_cancelling_the_activity_raises_the_flag_its_thread_work_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The wrapper tells thread work, which cannot be interrupted, to stop."""
    monkeypatch.setattr(activity, "in_activity", lambda: True)
    monkeypatch.setattr(activity, "heartbeat", lambda *details: None)
    flags: list[threading.Event | None] = []

    @_heartbeating
    async def work() -> None:
        """Wait to be cancelled, keeping the flag a worker thread would see."""
        flags.append(_ATTEMPT_CANCELLED.get())
        await asyncio.Event().wait()

    task = asyncio.create_task(work())
    while not flags:
        await asyncio.sleep(0.01)
    assert flags[0] is not None and not flags[0].is_set()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert flags[0].is_set()


def _attempt_dir(
    final_root: Path, kind: str, started: int, *, beat_seconds_ago: int | None
) -> Path:
    """A work dir named for `started`, with a marker last touched as stated."""
    root = final_root.with_name(f".run-id.{kind}-{started}-{uuid4().hex[:6]}")
    (root / "tasks").mkdir(parents=True)
    if beat_seconds_ago is not None:
        marker = _marker(root)
        marker.touch()
        stamp = time.time() - beat_seconds_ago
        os.utime(marker, (stamp, stamp))
    return root


async def test_a_finished_envelope_reclaims_only_attempts_that_stopped_beating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Liveness is the marker, not the start time: a long-running retry survives."""
    _, context, final_root = _heartbeat_context(tmp_path)
    report = validate_dataset_admission(
        tmp_path / "catalog", context.pipeline, mode="full"
    )
    final_root.parent.mkdir(parents=True)
    now = int(time.time())
    abandoned = [
        _attempt_dir(final_root, "curating", now - 7200, beat_seconds_ago=1800),
        _attempt_dir(final_root, "revalidating", now - 7200, beat_seconds_ago=1800),
    ]
    live_retry = _attempt_dir(final_root, "curating", now - 7200, beat_seconds_ago=20)
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.curate_dataset",
        lambda source_root, out_root, **kwargs: _curated_fixture(Path(out_root)),
    )

    _curate_atomically(context, report)

    assert not abandoned[0].exists()
    assert not _marker(abandoned[0]).exists()
    assert live_retry.exists()
    abandoned[0].mkdir()
    _marker(abandoned[0]).touch()
    os.utime(_marker(abandoned[0]), (now - 1800, now - 1800))
    _expected_manifest_digest(context, report)
    assert not any(path.exists() for path in abandoned)
    assert live_retry.exists()


async def test_the_heartbeat_keeps_an_attempts_marker_fresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The marker a sweep reads is refreshed by the same loop that beats."""
    monkeypatch.setattr(activity, "in_activity", lambda: True)
    monkeypatch.setattr(activity, "heartbeat", lambda *details: None)
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities._HEARTBEAT_INTERVAL",
        timedelta(milliseconds=20),
    )
    marked: list[Path] = []

    @_heartbeating
    async def work() -> None:
        """Register an attempt dir, then outlast several beats."""
        root = _attempt_root(tmp_path / "envelopes" / "run-id", "curating")
        marker = _marker(root)
        os.utime(marker, (1, 1))
        marked.append(marker)
        await asyncio.sleep(0.2)

    await work()

    assert marked[0].stat().st_mtime > time.time() - 60


def test_a_sweep_survives_another_sweep_removing_a_dir_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dir gone between the listing and the age check is skipped, not an error."""
    ghost = tmp_path / ".run-id.curating"
    monkeypatch.setattr(Path, "glob", lambda self, pattern: iter([ghost]))
    monkeypatch.setattr(Path, "is_dir", lambda self: True)

    _sweep_stale_attempts(tmp_path, ".*.curating")


def test_a_late_attempt_with_a_different_manifest_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only an identical finished envelope lets a late attempt drop its copy."""
    _, context, final_root = _heartbeat_context(tmp_path)
    report = validate_dataset_admission(
        tmp_path / "catalog", context.pipeline, mode="full"
    )
    final_root.mkdir(parents=True)
    (final_root / "harbor-dataset-manifest.v1.json").write_text('{"other": 1}')
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.curate_dataset",
        lambda source_root, out_root, **kwargs: _curated_fixture(Path(out_root)),
    )

    with pytest.raises(CurationRefused, match="incomplete_envelope_requires_operator"):
        _curate_atomically(context, report)

    assert final_root.joinpath("harbor-dataset-manifest.v1.json").read_text() == (
        '{"other": 1}'
    )
    assert not list(final_root.parent.glob(".run-id.curating-*"))
