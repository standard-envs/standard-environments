"""Unit tests for a score projection's board-mark and dequeue decisions."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest

from ge_api.services import (
    analyze_rebuild,
    analyze_stats,
    completed_rounds,
    leaderboard_totals,
    publication_ranking,
)
from ge_api.services import score_projection as sp

FAMILY = ("acme", "task")
OTHER = ("acme", "other")
OWNER = ("dataset", UUID(int=1))
JOB = UUID(int=2)
FINISHED_JOB = UUID(int=3)
RUN = UUID(int=4)
SECOND_JOB = UUID(int=5)


@pytest.fixture
def stages(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Replace projection's I/O seams with recorded responses."""
    state = SimpleNamespace(
        mark=AsyncMock(),
        held=Mock(),
        rebuild=Mock(),
        dequeue=AsyncMock(),
        registry=AsyncMock(),
    )
    monkeypatch.setattr(sp, "project_changes", AsyncMock(return_value={FAMILY: {"d"}}))
    monkeypatch.setattr(sp, "_note_projection", Mock())
    monkeypatch.setattr(sp, "_dequeue", state.dequeue)
    monkeypatch.setattr(completed_rounds, "mark_round_registry", state.registry)
    monkeypatch.setattr(
        publication_ranking, "refresh_publication_run_counts", AsyncMock()
    )
    monkeypatch.setattr(analyze_stats, "mark_family_boards", state.mark)
    monkeypatch.setattr(analyze_rebuild, "note_held_scores", state.held)
    monkeypatch.setattr(analyze_rebuild, "request_rebuilds", state.rebuild)
    monkeypatch.setattr(leaderboard_totals, "store_task_totals", AsyncMock())
    return state


async def project(plan: sp._Plan) -> None:
    """Project one family with an inert session and tally."""
    await sp._project_and_mark(
        SimpleNamespace(sync_session=None),  # type: ignore[arg-type]
        *FAMILY,
        plan,
        SimpleNamespace(laps={}, line=None),  # type: ignore[arg-type]
    )


async def test_projection_marks_its_family_for_rounds(stages: SimpleNamespace) -> None:
    """A projected family's registry mark contains its organization and task name."""
    plan = sp._Plan([SimpleNamespace(queue_id=11, job_id=JOB)], jobs={JOB})

    await project(plan)

    assert stages.registry.await_args.args[1] == {("acme", "task")}


async def test_a_score_not_still_running_requests_its_board(
    stages: SimpleNamespace,
) -> None:
    """A held score outside a running group marks now rather than holding the mark."""
    stages.mark.return_value = [OWNER]
    plan = sp._Plan(
        [SimpleNamespace(queue_id=11, job_id=JOB)],
        jobs={JOB},
        holds=True,
        going=False,
        marks={FAMILY},
    )

    await project(plan)

    stages.held.assert_not_called()
    assert stages.rebuild.call_args.kwargs["causes"] == {OWNER: {"score_data"}}


@pytest.mark.parametrize(
    ("removes", "expected"),
    [(False, {"score_data", "run_completion"}), (True, {"removal", "run_completion"})],
)
async def test_a_family_change_and_run_end_combine_causes(
    stages: SimpleNamespace, removes: bool, expected: set[str]
) -> None:
    """An owner reached by both marks gets both their distinct rebuild causes."""
    stages.mark.side_effect = [[OWNER], [OWNER]]
    plan = sp._Plan(
        [
            SimpleNamespace(queue_id=11, job_id=None),
            SimpleNamespace(queue_id=29, job_id=JOB),
        ],
        jobs={JOB},
        holds=True,
        marks_family=True,
        removes=removes,
        closed={RUN},
        finished={JOB},
        ended={OTHER},
        marks={FAMILY, OTHER},
    )

    await project(plan)

    assert stages.rebuild.call_args.kwargs["causes"] == {OWNER: expected}


async def test_family_change_marks_now_when_another_run_is_going(
    stages: SimpleNamespace,
) -> None:
    """A family-wide change marks immediately even with another run in progress."""
    stages.mark.side_effect = [[OWNER], [OWNER]]
    plan = sp._Plan(
        [
            SimpleNamespace(queue_id=11, job_id=None),
            SimpleNamespace(queue_id=29, job_id=JOB),
            SimpleNamespace(queue_id=37, job_id=SECOND_JOB),
        ],
        jobs={JOB, SECOND_JOB},
        holds=True,
        going=True,
        marks_family=True,
        removes=True,
        closed={RUN},
        finished={JOB},
        ended={OTHER},
        marks={FAMILY, OTHER},
    )

    await project(plan)

    stages.held.assert_not_called()
    assert stages.rebuild.call_args.kwargs["causes"] == {
        OWNER: {"removal", "run_completion"}
    }


async def test_a_closed_run_marks_all_jobs_and_dequeues_its_rows(
    stages: SimpleNamespace,
) -> None:
    """The run-end mark combines current and finished jobs and removes both rows."""
    stages.mark.return_value = [OWNER]
    plan = sp._Plan(
        [
            SimpleNamespace(queue_id=11, job_id=JOB),
            SimpleNamespace(queue_id=29, job_id=SECOND_JOB),
        ],
        jobs={JOB, SECOND_JOB},
        closed={RUN},
        finished={JOB, FINISHED_JOB},
        marks={FAMILY, OTHER},
    )

    await project(plan)

    assert stages.mark.await_args.kwargs["jobs"] == {JOB, SECOND_JOB, FINISHED_JOB}
    assert stages.rebuild.call_args.kwargs["run_finished"] is True
    assert stages.dequeue.await_args.args[1] == [11, 29]
