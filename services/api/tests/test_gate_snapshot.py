from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID

from ge_api.db.tables import Task, ValidityGateResult
from ge_api.gate_snapshot import build_gate_snapshot, serialize_gate_rows
from ge_core.models.task import GateOutcome


def test_snapshot_uses_validated_authoritative_outcome_and_web_contract() -> None:
    row = SimpleNamespace(
        task_id=UUID("0ddecafb-c12f-4a5f-bc19-e8b75a43720c"),
        digest="sha256:" + "a" * 64,
        nop_reward=0.0,
        oracle_reward=1.0,
        nop_exceptions=0,
        oracle_exceptions=0,
        gate_error=None,
        gate_error_detail=None,
        canary_present=True,
        schema_valid=True,
        quality_check_passed=False,
        quality_check_notes="corpus invariant failed",
        checked_at=datetime(2026, 8, 18, 12, tzinfo=UTC),
        passed=False,
        outcome=GateOutcome.CHECKS_FAILED,
    )

    snapshot = serialize_gate_rows(
        [row], extracted_at=datetime(2026, 8, 18, tzinfo=UTC)
    )

    assert snapshot["gateRowsTotal"] == 1
    assert snapshot["gateRowsNotRun"] == 0
    assert snapshot["gates"] == [
        {
            "taskId": "0ddecafb-c12f-4a5f-bc19-e8b75a43720c",
            "digest": "sha256:" + "a" * 64,
            "nopReward": 0.0,
            "oracleReward": 1.0,
            "nopExceptions": 0,
            "oracleExceptions": 0,
            "gateError": None,
            "gateErrorDetail": None,
            "canaryPresent": True,
            "schemaValid": True,
            "qualityCheckPassed": False,
            "qualityCheckNotes": "corpus invariant failed",
            "checkedAt": "2026-08-18T12:00:00Z",
            "passed": False,
            "outcome": "checks_failed",
        }
    ]


def test_snapshot_counts_explicit_not_run_rows() -> None:
    row = SimpleNamespace(
        task_id=UUID("0ddecafb-c12f-4a5f-bc19-e8b75a43720c"),
        digest="sha256:" + "b" * 64,
        nop_reward=None,
        oracle_reward=None,
        nop_exceptions=None,
        oracle_exceptions=None,
        gate_error=None,
        gate_error_detail=None,
        canary_present=False,
        schema_valid=False,
        quality_check_passed=False,
        quality_check_notes=None,
        checked_at=None,
        passed=False,
        outcome=GateOutcome.NOT_RUN,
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
