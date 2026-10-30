"""Refinement progress distinguishes an accepted launch from a waiting analysis."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.tables import Analysis
from ge_api.db.tables.skill_refinements import SkillRefinement
from ge_api.services.skill_refinement import refinement_record


@pytest.mark.parametrize(
    ("status", "execution", "started", "ended", "expected"),
    [
        (None, None, False, False, None),
        (AnalysisStatus.QUEUED, None, False, False, "queued"),
        (AnalysisStatus.QUEUED, "execution-1", False, False, "queued"),
        (AnalysisStatus.QUEUED, "", True, False, "queued"),
        (AnalysisStatus.QUEUED, "execution-1", True, False, "launched"),
        (AnalysisStatus.QUEUED, "execution-1", True, True, "launched"),
        (AnalysisStatus.READY, "execution-1", True, True, "ready"),
        (AnalysisStatus.FAILED, "execution-1", True, True, "failed"),
        (AnalysisStatus.CANCELLED, "execution-1", True, False, "cancelled"),
    ],
)
def test_refinement_execution_display_preserves_lifecycle(
    status, execution, started, ended, expected
):
    """A handle and launch timestamp prove submission, without changing domain state."""
    now = datetime.now(UTC)
    analysis = (
        Analysis(
            analysis_id=uuid4(),
            status=status,
            execution=execution,
            started_at=now if started else None,
            ended_at=now if ended else None,
        )
        if status is not None
        else None
    )
    row = SkillRefinement(
        refinement_id=uuid4(),
        context={},
        target={"plugin": "run-analysis"},
        objective="Require checked evidence",
        status="queued" if analysis else "prepared",
        candidate={},
        feedback=[],
        analysis_id=analysis.analysis_id if analysis else None,
        base_overlay_id=uuid4(),
        created_at=datetime.now(UTC),
    )
    record = refinement_record(row, analysis)
    assert record["execution_status"] == expected
    assert record["status"] == row.status
    if analysis is not None:
        assert analysis.status == status
