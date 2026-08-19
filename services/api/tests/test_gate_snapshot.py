from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from ge_api.db.tables import Task, ValidityGateResult
from ge_api.gate_snapshot import build_gate_snapshot, serialize_gate_rows
from ge_core.models.task import GateError
from ge_core.models.task import ValidityGateResult as GateModel


def test_snapshot_void_uses_only_categorical_gate_error() -> None:
    raw_gate_detail = "provider failed with sk-secret-internal"
    row = GateModel(
        task_id=UUID("0ddecafb-c12f-4a5f-bc19-e8b75a43720c"),
        digest="sha256:" + "a" * 64,
        gate_error=GateError.HARNESS_ERROR,
        gate_error_detail=raw_gate_detail,
        quality_check_notes="missing required file: instruction.md",
        checked_at=datetime(2026, 8, 18, 12, tzinfo=UTC),
    )

    snapshot = serialize_gate_rows(
        [row], extracted_at=datetime(2026, 8, 18, tzinfo=UTC)
    )

    assert snapshot["gateRowsTotal"] == 1
    assert snapshot["gateRowsNotRun"] == 0
    gate = snapshot["gates"][0]
    assert gate == {
        "taskId": "0ddecafb-c12f-4a5f-bc19-e8b75a43720c",
        "digest": "sha256:" + "a" * 64,
        "nopReward": None,
        "oracleReward": None,
        "nopExceptions": None,
        "oracleExceptions": None,
        "gateError": "harness_error",
        "canaryPresent": False,
        "schemaValid": False,
        "qualityCheckPassed": False,
        "checkedAt": "2026-08-18T12:00:00Z",
        "passed": False,
        "outcome": "void",
    }
    assert {"gateErrorDetail", "qualityCheckNotes", "schemaDiagnostics"}.isdisjoint(
        gate
    )


def test_snapshot_checks_failed_uses_only_categorical_check_state() -> None:
    row = GateModel(
        task_id=UUID("1ddecafb-c12f-4a5f-bc19-e8b75a43720c"),
        digest="sha256:" + "b" * 64,
        nop_reward=0.0,
        oracle_reward=1.0,
        nop_exceptions=0,
        oracle_exceptions=0,
        canary_present=True,
        schema_valid=True,
        quality_check_passed=False,
        quality_check_notes="private/path/reference.txt contains a credential",
        checked_at=datetime(2026, 8, 18, 13, tzinfo=UTC),
    )

    gate = serialize_gate_rows([row])["gates"][0]

    assert gate["gateError"] is None
    assert gate["outcome"] == "checks_failed"
    assert gate["canaryPresent"] is True
    assert gate["schemaValid"] is True
    assert gate["qualityCheckPassed"] is False
    assert {"gateErrorDetail", "qualityCheckNotes", "schemaDiagnostics"}.isdisjoint(
        gate
    )


def test_snapshot_counts_explicit_not_run_rows() -> None:
    row = GateModel(
        task_id=UUID("0ddecafb-c12f-4a5f-bc19-e8b75a43720c"),
        digest="sha256:" + "b" * 64,
    )
    assert serialize_gate_rows([row])["gateRowsNotRun"] == 1


async def test_snapshot_filters_to_exact_org_and_excludes_forks(session, users) -> None:
    rows = [
        Task(
            org="apex-agents",
            name="root",
            version=1,
            digest="sha256:" + "c" * 64,
            contributor_id="dev-contributor",
            title="root",
            domain="office",
        ),
        Task(
            org="apex-agents",
            name="fork",
            version=1,
            digest="sha256:" + "d" * 64,
            forked_from_digest="sha256:" + "c" * 64,
            contributor_id="dev-contributor",
            title="fork",
            domain="office",
        ),
        Task(
            org="other",
            name="root",
            version=1,
            digest="sha256:" + "e" * 64,
            contributor_id="dev-contributor",
            title="other",
            domain="office",
        ),
    ]
    session.add_all(rows)
    await session.flush()
    session.add_all(
        [ValidityGateResult(task_id=row.task_id, digest=row.digest) for row in rows]
    )
    await session.flush()

    payload = await build_gate_snapshot(session)

    assert [(gate["taskId"], gate["digest"]) for gate in payload["gates"]] == [
        (str(rows[0].task_id), rows[0].digest)
    ]
