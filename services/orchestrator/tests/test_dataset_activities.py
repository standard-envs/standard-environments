from __future__ import annotations

import asyncio
import dataclasses
import errno
import hashlib
import json
import logging
import os
import shlex
import subprocess
import tracemalloc
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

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
from ge_core.publish_progress import end_pass, start_pass
from ge_orchestrator.dataset_activities import (
    DatasetActivities,
    _approved_source_published_at,
    _contained,
    _curate_atomically,
    _curation_relative_license_evidence,
    _expected_manifest_digest,
    _pinned_definition,
    _pulsed,
    _task_total,
)
from ge_orchestrator.dataset_workflow import (
    PULSED_ACTIVITIES,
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
        "source_published_at_source": None,
        "source_published_at_kind": None,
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
    published_source = "https://huggingface.co/datasets/ServiceNow/BrowserGym"

    async def resolve_metadata(source_id: str, revision: str):
        """Return a dated Hugging Face metadata record with provenance."""
        assert source_id == "ServiceNow/BrowserGym"
        assert revision == "a" * 40
        return SimpleNamespace(
            published_at=published_at,
            published_at_source=published_source,
            published_at_kind="upstream_repo_created",
        )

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
    assert updates[-1][1]["source_published_at_source"] == published_source
    assert updates[-1][1]["source_published_at_kind"] == "upstream_repo_created"


async def test_prepare_keeps_the_resolved_date_when_a_retry_resolves_none(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retry whose lookup finds no date keeps the run's stored one."""
    definition, _ = _write_valid_catalog(tmp_path)
    resolved = datetime(2026, 6, 18, 21, 9, 53, tzinfo=UTC)
    resolved_source = "https://github.com/example/bench"
    context = SimpleNamespace(
        source_root=tmp_path / "enterpriseops",
        source_tasks_path=PurePosixPath("tasks"),
        definition=SimpleNamespace(**definition.model_dump(mode="json")),
        run=SimpleNamespace(
            source_published_at=resolved,
            source_published_at_source=resolved_source,
            source_published_at_kind="upstream_repo_created",
        ),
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
        return SimpleNamespace(
            published_at=None,
            published_at_source=None,
            published_at_kind=None,
        )

    monkeypatch.setattr(activities, "_context", load_context)
    monkeypatch.setattr(activities, "_update", record_update)
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.resolve_source_metadata",
        resolve_nothing,
    )

    await activities.prepare(_workflow_input(run_id="run", definition_id="definition"))

    assert updates[-1]["source_published_at"] == resolved
    assert updates[-1]["source_published_at_source"] == resolved_source
    assert updates[-1]["source_published_at_kind"] == "upstream_repo_created"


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

    async def committed_id(session, run_id, manifest_digest: str):
        """Model the publication link committed by the publisher."""
        del session, run_id, manifest_digest
        return publication_id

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
        "ge_orchestrator.dataset_activities.read_run_publication_id", committed_id
    )

    request = _workflow_input(run_id=str(uuid4()), definition_id="definition-id")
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

    async def committed_id(session, run_id, manifest_digest: str):
        """Model the publication link committed by the publisher."""
        del session, run_id, manifest_digest
        return uuid4()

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
        "ge_orchestrator.dataset_activities.read_run_publication_id", committed_id
    )
    request = _workflow_input(run_id=str(uuid4()), definition_id="definition-id")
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
                        "publication_run_finished",
                        "manifest",
                        "manifest",
                        "dataset publication refused: publication_run_finished",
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
    publisher_arguments: list[dict[str, object]] = []

    def make_publisher(**kwargs: object):
        """Capture the arguments used to construct the publisher."""
        publisher_arguments.append(kwargs)
        return SimpleNamespace(publish_reached=True)

    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.PostgresDatasetPublisher",
        make_publisher,
    )
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.HarborDatasetImporter", Importer
    )
    request = _workflow_input(run_id=str(uuid4()), definition_id="definition-id")
    await activities.curate(request)

    with pytest.raises(ApplicationError) as caught:
        await activities.publish(request)

    assert caught.value.type == "publication_refused"
    assert caught.value.non_retryable
    assert publisher_arguments[0]["run_id"] == UUID(request.run_id)
    assert caught.value.message == (
        "publication_run_finished: dataset publication refused: "
        "publication_run_finished"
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
        assert kwargs["source_published_at_source"] is None
        assert kwargs["source_published_at_kind"] == "manual_verified"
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


def test_curation_logs_its_pass_up_to_every_source_file_and_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Real curation counts each file read and each task, converted or not."""
    caplog.set_level(logging.INFO, logger="ge_core.publish_progress")
    monkeypatch.setattr("ge_core.publish_progress.monotonic", lambda: 0.0)
    catalog_root = tmp_path / "catalog"
    definition, _ = _write_valid_catalog(catalog_root)
    report = validate_dataset_admission(catalog_root, definition, mode="full")
    context = SimpleNamespace(
        source_root=catalog_root / "enterpriseops",
        source_tasks_path=PurePosixPath("tasks"),
        envelope_root=tmp_path / "envelopes" / "run-id",
        definition=SimpleNamespace(**definition.model_dump(mode="json")),
        run=SimpleNamespace(source_published_at=None),
    )

    # This catalog's receipt states a stand-in tree digest, which is not under test.
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities._curated_task_tree_digests",
        lambda envelope: {tree.identity: tree.digest for tree in report.task_trees},
    )

    _curate_atomically(context, report)

    tasks_root = context.source_root / "tasks"
    task_dirs = [path for path in tasks_root.iterdir() if path.is_dir()]
    files = sum(path.is_file() for task in task_dirs for path in task.rglob("*"))
    name = f"dataset={definition.catalog_dataset_id} stage=dataset_curate"
    total = len(task_dirs)
    assert [message.rsplit(" elapsed_s=", 1)[0] for message in caplog.messages] == [
        f"publish_progress {name} state=started files=0 tasks=0/{total}",
        f"publish_progress {name} state=done files={files} tasks={total}/{total}",
    ]


def test_a_refused_curation_leaves_its_pass_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A curator that raises does not leave a pass running."""
    caplog.set_level(logging.INFO, logger="ge_core.publish_progress")
    catalog_root = tmp_path / "catalog"
    definition, _ = _write_valid_catalog(catalog_root)
    report = validate_dataset_admission(catalog_root, definition, mode="full")
    context = SimpleNamespace(
        source_root=catalog_root / "enterpriseops",
        source_tasks_path=PurePosixPath("tasks"),
        envelope_root=tmp_path / "envelopes" / "run-id",
        definition=SimpleNamespace(**definition.model_dump(mode="json")),
        run=SimpleNamespace(source_published_at=None),
    )

    def refuse(source_root, out_root, **kwargs):
        """Stand in for a curator that refuses the tree."""
        raise CurationRefused("resource_limit", "tasks")

    monkeypatch.setattr("ge_orchestrator.dataset_activities.curate_dataset", refuse)

    with pytest.raises(CurationRefused):
        _curate_atomically(context, report)

    assert "stage=dataset_curate state=stopped" in caplog.messages[-1]


@pytest.mark.parametrize("marker", ["publish_progress", "state=stopped"])
@pytest.mark.parametrize("curate", [_curate_atomically, _expected_manifest_digest])
def test_a_raising_progress_line_keeps_the_curators_error_and_its_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, curate, marker: str
) -> None:
    """The curator's refusal is raised and the attempt folder is removed."""
    catalog_root = tmp_path / "catalog"
    definition, _ = _write_valid_catalog(catalog_root)
    report = validate_dataset_admission(catalog_root, definition, mode="full")
    context = SimpleNamespace(
        source_root=catalog_root / "enterpriseops",
        source_tasks_path=PurePosixPath("tasks"),
        envelope_root=tmp_path / "envelopes" / "run-id",
        definition=SimpleNamespace(**definition.model_dump(mode="json")),
        run=SimpleNamespace(source_published_at=None),
    )

    class Sink(logging.Handler):
        """A log handler that raises on every line holding the marker."""

        def emit(self, record: logging.LogRecord) -> None:
            """Fail the way a broken handler or filter does."""
            if marker in record.getMessage():
                raise RuntimeError("log sink exploded")

    def refuse(source_root, out_root, **kwargs):
        """Stand in for a curator that refuses after writing part of its output."""
        (out_root / "partial").mkdir(parents=True, exist_ok=True)
        raise CurationRefused("resource_limit", "tasks")

    monkeypatch.setattr("ge_orchestrator.dataset_activities.curate_dataset", refuse)
    progress = logging.getLogger("ge_core.publish_progress")
    monkeypatch.setattr(progress, "handlers", [Sink()])

    with pytest.raises(CurationRefused):
        curate(context, report)

    assert list((tmp_path / "envelopes").glob(".run-id.*")) == []


async def test_a_pipeline_activity_puts_its_run_on_its_progress_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Nothing stops two active runs of one dataset, so each line names its run."""
    caplog.set_level(logging.INFO, logger="ge_core.publish_progress")
    definition, _ = _write_valid_catalog(tmp_path / "catalog")
    run_id = uuid4()

    def no_database(settings):
        """Stop the activity at its first database read."""
        raise _ReachedExpunge(settings)

    monkeypatch.setattr("ge_orchestrator.dataset_activities.session_scope", no_database)
    request = _workflow_input(
        run_id=str(run_id),
        definition_id=str(uuid4()),
        definition=definition.model_dump(mode="json"),
    )

    with pytest.raises(_ReachedExpunge):
        await DatasetActivities(settings=SimpleNamespace())._context(request)  # type: ignore[arg-type]
    start_pass("object_upload", "d@1", files=1)
    end_pass()

    assert caplog.messages[-1].startswith(f"publish_progress run={run_id} dataset=d@1 ")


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
    assert len(set(output_roots)) == 1
    assert output_roots[0] != final_root
    assert updates[-1]["stage"] == "curate"


async def test_curate_cleans_up_an_interrupted_report_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog_root = tmp_path / "catalog"
    definition, _ = _write_valid_catalog(catalog_root)
    final_root = tmp_path / "envelopes" / "run-id"
    attempt_root = final_root.with_name(
        ".run-id.curating.1"
    )  # attempt 1: outside an activity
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

    assert not attempt_root.exists()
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


class _StageEntered(Exception):
    """Stops a stage once it has shown it runs inside a pulse."""


def _live_pulses() -> list[asyncio.Task[object]]:
    """Pulse loops still running on this event loop."""
    return [
        task
        for task in asyncio.all_tasks()
        if getattr(task.get_coro(), "__qualname__", "") == "heartbeating.<locals>.beat"
    ]


def _pulsing_env(
    beats: list[tuple[object, ...]], enough: asyncio.Event
) -> ActivityEnvironment:
    """An activity that pulses about every millisecond, keeping each pulse's details
    and setting `enough` at the third."""
    env = ActivityEnvironment()
    env.info = replace(
        env.info,
        heartbeat_timeout=timedelta(milliseconds=4),
        heartbeat_details=("saved",),
    )

    def record(*details: object) -> None:
        """Keep the pulse's details."""
        beats.append(details)
        if len(beats) >= 3:
            enough.set()

    env.on_heartbeat = record
    return env


async def _run_until_it_returns(
    env: ActivityEnvironment, step: Callable[..., Awaitable[object]], *args: object
) -> asyncio.Task[object]:
    """Run `step` and hand back its finished task. Nothing cancels it from outside: a
    run still going 5 s on fails the test, so only the pulse's own exit can end it."""
    run = asyncio.ensure_future(env.run(step, *args))
    done, _ = await asyncio.wait({run}, timeout=5)
    if not done:
        run.cancel()
        pytest.fail("the stage did not return by itself once its body ended")
    return run


async def test_each_long_stage_pulses_until_it_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The five stages given a heartbeat timeout repeat the last try's details on every
    pulse while they run and stop pulsing when they raise; no other stage pulses."""
    activities = DatasetActivities(
        settings=SimpleNamespace(  # type: ignore[arg-type]
            dataset_catalog_root=tmp_path
        )
    )
    pulsed = {
        f"dataset_{stage.__name__}"
        for stage in activities.all()
        if hasattr(stage, "__wrapped__")
    }
    assert pulsed == PULSED_ACTIVITIES

    beats: list[tuple[object, ...]] = []
    enough = asyncio.Event()
    env = _pulsing_env(beats, enough)

    pulses: list[asyncio.Task[object]] = []

    async def held_step(request: DatasetWorkflowInput):
        """Hold the stage until its third pulse, keep its pulse task, then stop it."""
        await enough.wait()
        pulses.extend(_live_pulses())
        raise _StageEntered

    monkeypatch.setattr(activities, "_context", held_step)
    request = _workflow_input(run_id="run-id", definition_id="definition-id")
    for name in sorted(PULSED_ACTIVITIES - {"dataset_cli_run_followup"}):
        beats.clear()
        enough.clear()
        pulses.clear()
        stage = getattr(activities, name.removeprefix("dataset_"))
        run = await _run_until_it_returns(env, stage, request)
        assert isinstance(run.exception(), _StageEntered)
        assert len(beats) >= 3
        assert set(beats) == {("saved",)}
        assert len(pulses) == 1
        assert pulses[0].cancelled()


async def test_a_pulsed_stage_stops_pulsing_when_it_returns() -> None:
    """A stage that returns ends its pulse with it."""
    beats: list[tuple[object, ...]] = []
    enough = asyncio.Event()
    env = _pulsing_env(beats, enough)

    pulses: list[asyncio.Task[object]] = []

    @_pulsed
    async def stage() -> str:
        """Return after the third pulse, keeping its pulse task."""
        await enough.wait()
        pulses.extend(_live_pulses())
        return "done"

    run = await _run_until_it_returns(env, stage)
    assert run.result() == "done"
    assert len(beats) >= 3
    assert len(pulses) == 1
    assert pulses[0].cancelled()


def _landable_fixture(out_root: Path) -> SimpleNamespace:
    """The curated fixture with a manifest a landed-envelope check accepts."""
    envelope = _curated_fixture(out_root)
    raw = json.dumps({"tasks": [{}], "conversion_failures": []}).encode()
    (out_root / "harbor-dataset-manifest.v1.json").write_bytes(raw)
    envelope.manifest_digest = f"sha256:{hashlib.sha256(raw).hexdigest()}"
    return envelope


def _curate_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, curate
) -> tuple[DatasetActivities, SimpleNamespace, AdmissionReport]:
    """A curate stage over a valid catalog whose curator is *curate*."""
    catalog_root = tmp_path / "catalog"
    definition, _ = _write_valid_catalog(catalog_root)
    report = validate_dataset_admission(catalog_root, definition, mode="full")
    context = SimpleNamespace(
        source_root=catalog_root / "enterpriseops",
        source_tasks_path=PurePosixPath("tasks"),
        envelope_root=tmp_path / "envelopes" / "run-id",
        definition=SimpleNamespace(**definition.model_dump(mode="json")),
        run=SimpleNamespace(source_published_at=None),
    )
    activities = DatasetActivities(
        settings=SimpleNamespace(  # type: ignore[arg-type]
            dataset_catalog_root=catalog_root
        )
    )

    async def load_context(request: DatasetWorkflowInput):
        """Serve the fixture context."""
        return context

    async def record_update(run_id: str, **values: object) -> None:
        """Drop the run projection write."""
        del run_id, values

    monkeypatch.setattr(activities, "_context", load_context)
    monkeypatch.setattr(activities, "_update", record_update)
    monkeypatch.setattr("ge_orchestrator.dataset_activities.curate_dataset", curate)
    return activities, context, report


async def test_a_zombie_curate_attempt_never_writes_into_the_landed_envelope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Attempt 2 lands while attempt 1's thread still writes: the envelope holds only
    attempt 2's files, and attempt 1 adopts it after checking its digest."""
    output_roots: list[Path] = []

    def curate(source_root, out_root, **kwargs):
        """Attempt 1 lets attempt 2 land mid-write, then writes on."""
        del source_root, kwargs
        output = Path(out_root)
        output_roots.append(output)
        envelope = _landable_fixture(output)
        (output / "written-by").write_text(f"attempt-{len(output_roots)}")
        if len(output_roots) == 1:
            _curate_atomically(context, report, attempt=2)
            (output / "late-object").write_bytes(b"after the retry landed")
        return envelope

    activities, context, report = _curate_stage(tmp_path, monkeypatch, curate)
    final_root = context.envelope_root

    result = await activities.curate(
        _workflow_input(run_id="run-id", definition_id="definition-id")
    )

    assert result.task_total == 1
    assert [root.name for root in output_roots] == [
        ".run-id.curating.1",
        ".run-id.curating.2",
        ".run-id.revalidating.1",
    ]
    assert final_root.joinpath("written-by").read_text() == "attempt-2"
    assert not final_root.joinpath("late-object").exists()
    assert not output_roots[0].exists()
    assert sorted(path.name for path in final_root.parent.iterdir()) == ["run-id"]


async def test_an_envelope_landing_during_the_check_is_adopted_not_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rename landing between curate's root and manifest reads is adopted after its
    digest check, never refused as a partial root."""

    def curate(source_root, out_root, **kwargs):
        """Curate the landable fixture envelope."""
        del source_root, kwargs
        return _landable_fixture(Path(out_root))

    activities, context, report = _curate_stage(tmp_path, monkeypatch, curate)
    manifest = context.envelope_root / "harbor-dataset-manifest.v1.json"
    real_is_file = Path.is_file
    landed: list[bool] = []

    def is_file(path: Path) -> bool:
        """Land the envelope right after the first manifest read."""
        found = real_is_file(path)
        if path == manifest and not landed:
            landed.append(True)
            _curate_atomically(context, report, attempt=2)
        return found

    monkeypatch.setattr(Path, "is_file", is_file)

    result = await activities.curate(
        _workflow_input(run_id="run-id", definition_id="definition-id")
    )

    assert landed == [True]
    assert result.task_total == 1


async def test_an_envelope_winning_the_rename_is_adopted_by_the_loser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An attempt whose own rename collides with an envelope that landed after its last
    check adopts that envelope by digest in the same attempt."""

    def curate(source_root, out_root, **kwargs):
        """Curate the landable fixture envelope."""
        del source_root, kwargs
        return _landable_fixture(Path(out_root))

    activities, context, report = _curate_stage(tmp_path, monkeypatch, curate)
    real_rename = os.rename
    landed: list[bool] = []

    def rename(source: Path, target: Path) -> None:
        """Land a competing attempt first, then fail this rename on its envelope."""
        if landed:
            return real_rename(source, target)
        landed.append(True)
        _curate_atomically(context, report, attempt=2)
        raise OSError(errno.ENOTEMPTY, os.strerror(errno.ENOTEMPTY), str(target))

    monkeypatch.setattr("ge_orchestrator.dataset_activities.os.rename", rename)

    result = await activities.curate(
        _workflow_input(run_id="run-id", definition_id="definition-id")
    )

    assert landed == [True]
    assert result.task_total == 1
    parent = context.envelope_root.parent
    assert sorted(path.name for path in parent.iterdir()) == ["run-id"]


async def test_curate_removes_earlier_attempts_staging_once_the_envelope_lands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Staging killed attempts left, numbered or from an older worker, is removed when
    a later attempt lands."""

    def curate(source_root, out_root, **kwargs):
        """Curate the fixture envelope."""
        del source_root, kwargs
        return _curated_fixture(Path(out_root))

    activities, context, _ = _curate_stage(tmp_path, monkeypatch, curate)
    parent = context.envelope_root.parent
    for left in (".run-id.curating", ".run-id.curating.1", ".run-id.revalidating.1"):
        parent.joinpath(left, "tasks").mkdir(parents=True)
        parent.joinpath(left, "tasks", "partial-object").write_bytes(b"partial")
    env = ActivityEnvironment()
    env.info = dataclasses.replace(env.info, attempt=2)

    result = await env.run(
        activities.curate,
        _workflow_input(run_id="run-id", definition_id="definition-id"),
    )

    assert result.task_total == 1
    assert sorted(path.name for path in parent.iterdir()) == ["run-id"]


async def test_an_envelope_root_without_a_manifest_is_refused_before_curating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A root some writer left without a manifest needs an operator; nothing curates."""
    calls: list[Path] = []

    def curate(source_root, out_root, **kwargs):
        """Record a curation that should not happen."""
        del source_root, kwargs
        calls.append(Path(out_root))
        return _curated_fixture(Path(out_root))

    activities, context, _ = _curate_stage(tmp_path, monkeypatch, curate)
    context.envelope_root.joinpath("tasks").mkdir(parents=True)

    with pytest.raises(ApplicationError) as caught:
        await activities.curate(
            _workflow_input(run_id="run-id", definition_id="definition-id")
        )

    assert caught.value.type == "incomplete_envelope_requires_operator"
    assert caught.value.non_retryable
    assert calls == []


async def test_publish_records_upload_time_and_keeps_it_on_duplicate_and_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the initial upload contributes to the projection's upload time."""
    from unittest.mock import AsyncMock

    from ge_core import publish_progress

    dataset_id = uuid4()
    context = SimpleNamespace(
        envelope_root=tmp_path,
        definition=SimpleNamespace(task_count=1),
        run=SimpleNamespace(
            manifest_digest=_digest(b"manifest"),
            requested_by="admin",
            publication_dataset_id=None,
        ),
    )
    activities = DatasetActivities()
    clock = [200.0]
    monkeypatch.setattr(publish_progress, "monotonic", lambda: clock[0])
    monkeypatch.setattr(activities, "_context", AsyncMock(return_value=context))
    monkeypatch.setattr(activities, "_load_admission_report", AsyncMock())
    monkeypatch.setattr(activities, "_require_retained_report", AsyncMock())
    update = AsyncMock()
    monkeypatch.setattr(activities, "_update", update)

    @asynccontextmanager
    async def session_scope(_settings: object):
        """Return the requesting admin without a database connection."""
        user = SimpleNamespace(user_id="admin", role=Role.ADMIN, display_name="Admin")
        yield SimpleNamespace(get=AsyncMock(return_value=user))

    reports = iter(("accepted", "duplicate"))

    async def import_dataset(_location: object, digest: str):
        """Model one upload followed by two exact duplicates."""
        status = next(reports)
        if status == "accepted":
            publish_progress.start_pass("object_upload", "test@1")
            clock[0] += 2.375
            publish_progress.end_pass()
        return SimpleNamespace(status=status, manifest_digest=digest)

    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.session_scope", session_scope
    )
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.build_object_storage", lambda _: object()
    )
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.HarborDatasetImporter",
        lambda **_: SimpleNamespace(import_harbor_dataset=import_dataset),
    )
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.read_run_publication_id",
        AsyncMock(return_value=dataset_id),
    )
    request = _workflow_input(run_id=str(uuid4()), definition_id="def-id")

    await activities.publish(request)
    context.run.publication_dataset_id = dataset_id
    await activities.publish(request)
    await activities.replay(request)

    assert [call.kwargs for call in update.await_args_list] == [
        {"stage": "publish"},
        {"upload_seconds": 2.375},
        {"stage": "publish"},
        {"stage": "replay", "replay_verified": True},
    ]


@pytest.mark.parametrize(
    ("activity_name", "replay"), [("publish", False), ("replay", True)]
)
@pytest.mark.parametrize("reuse_enabled", [False, True])
@pytest.mark.parametrize("with_taxonomy_report", [False, True])
@pytest.mark.parametrize(
    ("resumable", "declared"), [(False, False), (True, False), (True, True)]
)
async def test_publish_and_replay_pass_predecessor_publisher_to_importer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    activity_name: str,
    replay: bool,
    reuse_enabled: bool,
    with_taxonomy_report: bool,
    resumable: bool,
    declared: bool,
) -> None:
    """Keep run-scoped predecessor checks wired through both activities."""
    from unittest.mock import AsyncMock, Mock

    from ge_api.services.dataset_upload_inventory import UploadInventory
    from ge_core.ports.storage import InventoryStorage
    from ge_core.task_taxonomy import (
        OPENROUTER_JEV_MODEL,
        OPENROUTER_TAXONOMY_PROVIDER,
        TAXONOMY_CLASSIFIER_VERSION,
        TAXONOMY_REGISTRY,
        TaxonomyAssignment,
        TaxonomyAxis,
    )
    from ge_core.taxonomy_report import TaskTaxonomyResult, TaxonomyReport
    from ge_orchestrator import dataset_activities as activity_module
    from ge_orchestrator.dataset_predecessor import PredecessorCheckingPublisher
    from ge_orchestrator.taxonomy_classification import REPORT_NAME, write_report

    settings = ApiSettings(dataset_import_snapshot_parent=tmp_path / "snapshots")
    assert settings.dataset_reuse_predecessor is False
    if reuse_enabled:
        settings = settings.model_copy(update={"dataset_reuse_predecessor": True})
    storage = Mock(spec=InventoryStorage) if resumable else object()
    confirmed = frozenset({_digest(b"saved")})
    recover = AsyncMock(return_value=confirmed if declared else None)
    monkeypatch.setattr(UploadInventory, "recover", recover)
    dataset_id = uuid4()
    harbor_name = "enterpriseops/incident-1"
    manifest = {"tasks": [{"harbor_name": harbor_name}]}
    raw_manifest = _canonical_bytes(manifest)
    run = SimpleNamespace(
        manifest_digest=_digest(raw_manifest),
        requested_by="admin",
        publication_dataset_id=dataset_id if replay else None,
    )
    if with_taxonomy_report:
        taxonomy = TaxonomyReport(
            taxonomy_version=TAXONOMY_REGISTRY.version,
            classifier_version=TAXONOMY_CLASSIFIER_VERSION,
            tasks=(
                TaskTaxonomyResult(
                    harbor_name=harbor_name,
                    source_task_id="incident-1",
                    evidence_digest=_digest(b"evidence"),
                    provider=OPENROUTER_TAXONOMY_PROVIDER,
                    requested_model=OPENROUTER_JEV_MODEL,
                    resolved_model=OPENROUTER_JEV_MODEL,
                    fallback_reason=None,
                    assignments=(
                        TaxonomyAssignment(
                            TaxonomyAxis.DOMAIN, "business_operations", 0.98, True
                        ),
                        TaxonomyAssignment(
                            TaxonomyAxis.CAPABILITY, "workflow_execution", 0.97, True
                        ),
                    ),
                ),
            ),
        )
        write_report(tmp_path / REPORT_NAME, taxonomy)
        (tmp_path / activity_module.MANIFEST_NAME).write_bytes(raw_manifest)
        run.taxonomy_report_digest = taxonomy.digest
    context = SimpleNamespace(
        envelope_root=tmp_path,
        definition=SimpleNamespace(task_count=1),
        run=run,
    )
    activities = DatasetActivities(settings=settings)
    monkeypatch.setattr(activities, "_context", AsyncMock(return_value=context))
    monkeypatch.setattr(activities, "_update", AsyncMock())
    monkeypatch.setattr(activities, "_load_admission_report", AsyncMock())
    monkeypatch.setattr(activities, "_require_retained_report", AsyncMock())

    requested_settings: list[object] = []

    @asynccontextmanager
    async def session_scope(received_settings: object):
        """Return the requesting admin and record which settings selected the store."""
        requested_settings.append(received_settings)
        user = SimpleNamespace(user_id="admin", role=Role.ADMIN, display_name="Admin")
        yield SimpleNamespace(get=AsyncMock(return_value=user))

    publisher = Mock()
    import_dataset = AsyncMock(
        return_value=SimpleNamespace(
            status="duplicate" if replay else "accepted",
            manifest_digest=run.manifest_digest,
        )
    )
    importer = Mock(return_value=SimpleNamespace(import_harbor_dataset=import_dataset))
    monkeypatch.setattr(activity_module, "session_scope", session_scope)
    monkeypatch.setattr(activity_module, "build_object_storage", lambda _: storage)
    monkeypatch.setattr(activity_module, "PostgresDatasetPublisher", publisher)
    monkeypatch.setattr(activity_module, "HarborDatasetImporter", importer)
    monkeypatch.setattr(
        activity_module,
        "read_run_publication_id",
        AsyncMock(return_value=dataset_id),
    )

    request = _workflow_input(run_id=str(uuid4()), definition_id="definition-id")
    await getattr(activities, activity_name)(request)

    wrapped = importer.call_args.kwargs["publisher"]
    assert isinstance(wrapped, PredecessorCheckingPublisher)
    assert wrapped.publisher is publisher.return_value
    assert wrapped.run is run
    assert wrapped.storage is storage
    assert wrapped.replay is replay
    prepare_reuse = importer.call_args.kwargs["prepare_reuse"]
    resume = resumable and not replay
    if reuse_enabled or resume:
        assert prepare_reuse.func == wrapped.prepare_reuse
        base = object()
        resolve = AsyncMock(return_value=base)
        monkeypatch.setattr(PredecessorCheckingPublisher, "_resolve", resolve)
        reuse = await prepare_reuse(manifest, run.manifest_digest)
        assert reuse.taxonomy_required is with_taxonomy_report
        assert reuse.stream is resume
        recovered = resume and declared
        assert reuse.confirmed == (confirmed if recovered else frozenset())
        assert reuse.predecessor is (base if reuse_enabled and not recovered else None)
        if reuse_enabled:
            resolve.assert_awaited_once_with(manifest, run.manifest_digest)
            assert reuse.publisher is publisher.return_value
        else:
            resolve.assert_not_awaited()
            assert reuse.publisher is wrapped
    else:
        assert prepare_reuse is None
    if resume:
        recover.assert_awaited_once_with(manifest)
    else:
        recover.assert_not_awaited()
    requested_settings.clear()
    async with wrapped.sessions():
        pass
    assert requested_settings == [settings]


@pytest.mark.parametrize("inventory", [True, False])
async def test_deferred_upload_retries_when_retained_digests_become_due(
    monkeypatch: pytest.MonkeyPatch,
    inventory: bool,
) -> None:
    """Do not exhaust Temporal's attempts while the failed key is still cooling down."""
    from unittest.mock import AsyncMock

    from ge_api.services.dataset_transfers import DeferredUploads
    from ge_api.services.dataset_upload_inventory import InventoryUnavailable

    activities = DatasetActivities(settings=ApiSettings())
    monkeypatch.setattr(activities, "_context", AsyncMock())
    monkeypatch.setattr(activities, "_update", AsyncMock())
    monkeypatch.setattr(
        activities,
        "_publish_once",
        AsyncMock(
            side_effect=InventoryUnavailable("inventory unavailable")
            if inventory
            else DeferredUploads({"object"})
        ),
    )
    request = _workflow_input(run_id=str(uuid4()), definition_id="definition-id")
    with pytest.raises(ApplicationError) as error:
        await activities.publish(request)
    assert error.value.type == "dataset_upload_deferred"
    assert error.value.next_retry_delay == timedelta(minutes=2)


@pytest.mark.parametrize("matches", [False, True])
async def test_publish_acknowledgement_loss_uses_committed_run_without_cas(
    matches: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lost activity response after commit must not trigger another transfer."""
    from unittest.mock import AsyncMock, Mock

    from ge_orchestrator import dataset_activities as module

    dataset_id, run_id = uuid4(), uuid4()
    activities = DatasetActivities(settings=ApiSettings())
    context = SimpleNamespace(
        run=SimpleNamespace(
            manifest_digest=_digest(b"manifest"),
            requested_by="admin",
            publication_dataset_id=dataset_id,
        ),
        definition=SimpleNamespace(task_count=1),
        envelope_root=tmp_path,
    )
    monkeypatch.setattr(activities, "_load_admission_report", AsyncMock())
    monkeypatch.setattr(activities, "_require_retained_report", AsyncMock())
    admin = SimpleNamespace(user_id="admin", role=Role.ADMIN, display_name="Admin")
    session = SimpleNamespace(
        get=AsyncMock(return_value=admin), scalar=AsyncMock(return_value=dataset_id)
    )
    scope = Mock(return_value=AsyncMock())
    scope.return_value.__aenter__.return_value = session
    monkeypatch.setattr(module, "session_scope", scope)
    storage = Mock(side_effect=AssertionError("ack recovery touched storage"))
    monkeypatch.setattr(module, "build_object_storage", storage)
    if matches:
        result = await activities._publish_once(context, str(run_id))
        assert result.dataset_id == str(dataset_id) and result.status == "duplicate"
    else:
        session.scalar.return_value = None
        with pytest.raises(ApplicationError, match="publication_link_mismatch"):
            await activities._publish_once(context, str(run_id))
    query = session.scalar.await_args.args[0]
    assert "dataset_pipeline_runs" in str(query)
    assert run_id in query.compile().params.values()
    assert context.run.manifest_digest in query.compile().params.values()
    storage.assert_not_called()


async def test_followup_activity_runs_the_script_and_reports_its_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The activity passes a per-run report path and reports whether it was written."""
    reports_dir = tmp_path / "reports"
    seen = tmp_path / "seen"
    script = tmp_path / "scripts" / "cli-run-followup.sh"
    script.parent.mkdir()
    script.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$GE_CLI_RUN_FOLLOWUP_REPORT_PATH"'
        f" >> {shlex.quote(str(seen))}\n"
        'if [ "${WRITE_REPORT:-0}" = "1" ]; then\n'
        '  mkdir -p "$(dirname -- "$GE_CLI_RUN_FOLLOWUP_REPORT_PATH")"\n'
        '  printf "{}\\n" > "$GE_CLI_RUN_FOLLOWUP_REPORT_PATH"\n'
        "fi\n"
        'exit "${FOLLOWUP_EXIT:-0}"\n'
    )
    script.chmod(0o755)
    monkeypatch.setenv("GE_CLI_RUN_FOLLOWUP_REPORT_DIR", str(reports_dir))
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.repo_root", lambda _start: tmp_path
    )
    activities = DatasetActivities(ApiSettings())
    environment = ActivityEnvironment()
    await environment.run(activities.cli_run_followup, "run-1")

    monkeypatch.setenv("FOLLOWUP_EXIT", "1")
    monkeypatch.setenv("WRITE_REPORT", "1")
    with pytest.raises(ApplicationError) as written_exc:
        await environment.run(activities.cli_run_followup, "run-1")
    assert written_exc.value.non_retryable

    monkeypatch.setenv("FOLLOWUP_EXIT", "2")
    monkeypatch.setenv("WRITE_REPORT", "0")
    with pytest.raises(ApplicationError) as missing_exc:
        await environment.run(activities.cli_run_followup, "run-1")
    assert missing_exc.value.non_retryable

    paths = [Path(line) for line in seen.read_text().splitlines()]
    assert len(paths) == 3
    assert len(set(paths)) == 3
    assert all(path.parent == reports_dir for path in paths)
    assert f"exited 1; report: {paths[1]}" in str(written_exc.value)
    assert paths[1].is_file()
    assert f"exited 2; no report written at {paths[2]}" in str(missing_exc.value)
    assert not paths[2].exists()


@pytest.mark.parametrize("run_id", ["../evil/run", ""])
async def test_followup_activity_sanitizes_run_id_in_report_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run_id: str
) -> None:
    """Arbitrary or empty run IDs still keep the report path inside the report dir."""
    reports_dir = tmp_path / "reports"
    seen = tmp_path / "seen"
    script = tmp_path / "scripts" / "cli-run-followup.sh"
    script.parent.mkdir()
    script.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$GE_CLI_RUN_FOLLOWUP_REPORT_PATH"'
        f" > {shlex.quote(str(seen))}\n"
        "exit 1\n"
    )
    script.chmod(0o755)
    monkeypatch.setenv("GE_CLI_RUN_FOLLOWUP_REPORT_DIR", str(reports_dir))
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.repo_root", lambda _start: tmp_path
    )
    with pytest.raises(ApplicationError) as raised:
        await ActivityEnvironment().run(
            DatasetActivities(ApiSettings()).cli_run_followup, run_id
        )
    report_path = Path(seen.read_text().strip())
    assert report_path.parent == reports_dir
    assert f"no report written at {report_path}" in str(raised.value)


async def test_followup_activity_surfaces_unreadable_report_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An OSError while checking the report path is reported instead of masked."""
    reports_dir = tmp_path / "reports"
    seen = tmp_path / "seen"
    script = tmp_path / "scripts" / "cli-run-followup.sh"
    script.parent.mkdir()
    script.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$GE_CLI_RUN_FOLLOWUP_REPORT_PATH"'
        f" > {shlex.quote(str(seen))}\n"
        "exit 1\n"
    )
    script.chmod(0o755)
    monkeypatch.setenv("GE_CLI_RUN_FOLLOWUP_REPORT_DIR", str(reports_dir))
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.repo_root", lambda _start: tmp_path
    )
    real_is_file = Path.is_file

    def _deny_report(self: Path) -> bool:
        """Raise PermissionError for paths under the test report directory."""
        if self.parent == reports_dir:
            raise PermissionError("denied")
        return real_is_file(self)

    monkeypatch.setattr(Path, "is_file", _deny_report)
    with pytest.raises(ApplicationError) as raised:
        await ActivityEnvironment().run(
            DatasetActivities(ApiSettings()).cli_run_followup, "run-1"
        )
    report_path = Path(seen.read_text().strip())
    assert raised.value.non_retryable
    assert f"report path {report_path} unavailable:" in str(raised.value)


def test_followup_script_honors_optional_report_path_env(tmp_path: Path) -> None:
    """The script honors GE_CLI_RUN_FOLLOWUP_REPORT_PATH and falls back when empty."""
    script = Path(__file__).resolve().parents[3] / "scripts" / "cli-run-followup.sh"
    fake_uv = tmp_path / "fake-uv"
    fake_uv.write_text(
        "#!/bin/sh\n"
        'report=""\n'
        'while [ "$#" -gt 0 ]; do\n'
        '  if [ "$1" = "--report" ]; then\n'
        '    report="$2"\n'
        "    shift 2\n"
        "    continue\n"
        "  fi\n"
        "  shift\n"
        "done\n"
        'if [ "${WRITE_REPORT:-0}" = "1" ]; then\n'
        '  printf "{}\\n" > "$report"\n'
        "fi\n"
        'exit "${UV_EXIT:-0}"\n'
    )
    fake_uv.chmod(0o755)
    base_env = {
        **os.environ,
        "GE_CLI_RUN_FOLLOWUP_UV_BIN": str(fake_uv),
        "GE_CLI_RUN_FOLLOWUP_CATALOG_ROOT": str(tmp_path / "catalog"),
        "GE_CLI_RUN_FOLLOWUP_JOBS_ROOT": str(tmp_path / "jobs"),
    }

    custom_path = tmp_path / "nested" / "custom-run.json"
    other_dir = tmp_path / "other"
    res = subprocess.run(
        [str(script)],
        env={
            **base_env,
            "GE_CLI_RUN_FOLLOWUP_REPORT_PATH": str(custom_path),
            "GE_CLI_RUN_FOLLOWUP_REPORT_DIR": str(other_dir),
            "WRITE_REPORT": "1",
            "UV_EXIT": "0",
        },
        check=False,
    )
    assert res.returncode == 0
    assert custom_path.is_file()
    latest = custom_path.parent / "latest.json"
    assert latest.is_symlink()
    assert os.readlink(latest) == custom_path.name
    assert not other_dir.exists()

    fallback_dir = tmp_path / "fallback"
    res_empty = subprocess.run(
        [str(script)],
        env={
            **base_env,
            "GE_CLI_RUN_FOLLOWUP_REPORT_PATH": "",
            "GE_CLI_RUN_FOLLOWUP_REPORT_DIR": str(fallback_dir),
            "WRITE_REPORT": "1",
            "UV_EXIT": "0",
        },
        check=False,
    )
    assert res_empty.returncode == 0
    fallback_latest = fallback_dir / "latest.json"
    assert fallback_latest.is_symlink()
    assert (fallback_dir / os.readlink(fallback_latest)).is_file()

    early_path = tmp_path / "early" / "early-fail.json"
    res_early = subprocess.run(
        [str(script)],
        env={
            **base_env,
            "GE_CLI_RUN_FOLLOWUP_REPORT_PATH": str(early_path),
            "WRITE_REPORT": "0",
            "UV_EXIT": "2",
        },
        check=False,
    )
    assert res_early.returncode == 2
    assert not early_path.exists()
    assert not (early_path.parent / "latest.json").exists()


async def test_a_missing_followup_checkout_root_fails_without_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing checkout root is a non-retryable failure."""
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.repo_root", lambda _start: None
    )
    with pytest.raises(ApplicationError, match="checkout root not found") as raised:
        await ActivityEnvironment().run(
            DatasetActivities(ApiSettings()).cli_run_followup, "run-1"
        )
    assert raised.value.non_retryable


async def test_a_timed_out_followup_kills_the_script_group_without_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exceeding the local deadline kills the script group without retrying."""
    reports_dir = tmp_path / "reports"
    seen = tmp_path / "seen"
    child = tmp_path / "child"
    script = tmp_path / "scripts" / "cli-run-followup.sh"
    script.parent.mkdir()
    script.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$GE_CLI_RUN_FOLLOWUP_REPORT_PATH"'
        f" > {shlex.quote(str(seen))}\n"
        f"sleep 30 &\necho $! > {child}\nwait\n"
    )
    script.chmod(0o755)
    monkeypatch.setenv("GE_CLI_RUN_FOLLOWUP_REPORT_DIR", str(reports_dir))
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.repo_root", lambda _start: tmp_path
    )
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.CLI_RUN_FOLLOWUP_SUBPROCESS_TIMEOUT",
        timedelta(seconds=0.2),
    )
    with pytest.raises(ApplicationError, match="timed out") as raised:
        await ActivityEnvironment().run(
            DatasetActivities(ApiSettings()).cli_run_followup, "run-1"
        )
    assert raised.value.non_retryable
    report_path = Path(seen.read_text().strip())
    assert report_path.parent == reports_dir
    assert f"no report written at {report_path}" in str(raised.value)
    pid = int(child.read_text().strip())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


async def test_a_missing_followup_script_fails_without_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A script that cannot start is a non-retryable failure."""
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.repo_root", lambda _start: tmp_path
    )
    with pytest.raises(ApplicationError, match="could not start") as raised:
        await ActivityEnvironment().run(
            DatasetActivities(ApiSettings()).cli_run_followup, "run-1"
        )
    assert raised.value.non_retryable


async def test_a_cancelled_followup_kills_the_script_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelling the activity kills the script and the child it spawned."""
    ready = tmp_path / "ready"
    os.mkfifo(ready)
    script = tmp_path / "scripts" / "cli-run-followup.sh"
    script.parent.mkdir()
    script.write_text(
        f"#!/bin/sh\nexec 3> {shlex.quote(str(ready))}\n"
        "sleep 30 >&3 2>/dev/null &\nprintf 'ready\\n' >&3\nexec 3>&-\nwait\n"
    )
    script.chmod(0o755)
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.repo_root", lambda _start: tmp_path
    )
    spawned = asyncio.Event()
    real_create_subprocess_exec = asyncio.create_subprocess_exec

    async def _track_subprocess(
        *args: object, **kwargs: object
    ) -> asyncio.subprocess.Process:
        """Signal once create_subprocess_exec hands the process to the activity."""
        process = await real_create_subprocess_exec(*args, **kwargs)  # type: ignore[arg-type]
        spawned.set()
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _track_subprocess)
    loop = asyncio.get_running_loop()
    child_ready: asyncio.Future[None] = loop.create_future()
    child_exited: asyncio.Future[None] = loop.create_future()
    buf = bytearray()
    read_fd = os.open(ready, os.O_RDONLY | os.O_NONBLOCK)
    write_fd: int | None = os.open(ready, os.O_WRONLY | os.O_NONBLOCK)

    def _on_readable() -> None:
        """Track child readiness and process-group exit via FIFO EOF."""
        try:
            chunk = os.read(read_fd, 64)
        except BlockingIOError:
            return
        if chunk:
            buf.extend(chunk)
            if b"\n" in buf and not child_ready.done():
                child_ready.set_result(None)
        elif not child_exited.done():
            loop.remove_reader(read_fd)
            child_exited.set_result(None)

    loop.add_reader(read_fd, _on_readable)
    environment = ActivityEnvironment()
    task = asyncio.create_task(
        environment.run(DatasetActivities(ApiSettings()).cli_run_followup, "run-1")
    )
    try:
        async with asyncio.timeout(5):
            await asyncio.gather(spawned.wait(), child_ready)
        if write_fd is not None:
            os.close(write_fd)
            write_fd = None
        assert not child_exited.done()
        environment.cancel()
        async with asyncio.timeout(5):
            with pytest.raises(asyncio.CancelledError):
                await task
            await child_exited
    except BaseException:
        if not task.done():
            environment.cancel()
            await asyncio.gather(task, return_exceptions=True)
        raise
    finally:
        loop.remove_reader(read_fd)
        os.close(read_fd)
        if write_fd is not None:
            os.close(write_fd)


async def test_followup_discards_large_unterminated_stderr_without_buffering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Large unterminated stderr is discarded without buffering in worker memory."""
    script = tmp_path / "scripts" / "cli-run-followup.sh"
    script.parent.mkdir()
    script.write_text(
        "#!/bin/sh\n"
        'awk \'BEGIN { chunk = sprintf("%01000d", 0);'
        ' for (i = 0; i < 4000; i++) printf "%s", chunk }\' >&2\n'
        "exit 1\n"
    )
    script.chmod(0o755)
    reports_dir = tmp_path / "reports"
    monkeypatch.setenv("GE_CLI_RUN_FOLLOWUP_REPORT_DIR", str(reports_dir))
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.repo_root", lambda _start: tmp_path
    )
    was_tracing = tracemalloc.is_tracing()
    if not was_tracing:
        tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        before, _ = tracemalloc.get_traced_memory()
        with pytest.raises(ApplicationError) as raised:
            await ActivityEnvironment().run(
                DatasetActivities(ApiSettings()).cli_run_followup, "run-1"
            )
        _, peak = tracemalloc.get_traced_memory()
    finally:
        if not was_tracing:
            tracemalloc.stop()
    assert peak - before < 1024 * 1024
    assert raised.value.non_retryable
    assert f"no report written at {reports_dir}/" in str(raised.value)
