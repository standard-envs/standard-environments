"""The Analyze board's per-trial inputs the projector stores beside the registry's
metrics: a failed trial's failure class, its agent-failure measure, and a run's
retried spend, each equal to what the board derived from raw rows before."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
import sqlalchemy as sa
from custom_benchmark_rounds_api_support import _trial
from session_reads_support import Rows

from ge_api.db.tables import (
    TrialMetricValue,
    TrialOutcome,
)
from ge_api.services import score_projection
from ge_api.services.board_inputs import (
    agent_failure_value,
    class_of_failure,
    retry_spend,
)
from ge_core.harbor.attempt_outcome import ATTEMPT_OUTCOME_KEY
from ge_core.metering.payer import AttemptOutcome, Payer, payer_for


async def _failed(session, group, task, reason):
    """One failed attempt as ingest records it, its job carrying *reason*."""
    job, trial = await _trial(session, group, task, reward=None)
    trial.harbor_payload = {**trial.harbor_payload, ATTEMPT_OUTCOME_KEY: "failed"}
    job.failure_reason = reason
    await session.flush()
    return job, trial


async def _outcomes(session):
    """Stored outcomes by trial id."""
    return {o.trial_id: o for o in await session.scalars(sa.select(TrialOutcome))}


async def _values(session, key):
    """Stored metric rows of *key*, by trial id."""
    return {
        r.trial_id: r.value
        for r in await session.scalars(
            sa.select(TrialMetricValue).where(TrialMetricValue.metric_key == key)
        )
    }


def test_agent_failure_value_truth_table():
    """The measure the board counted: 0 scored, 1 agent failure, none otherwise."""
    assert agent_failure_value("scored", None) == 0.0
    assert agent_failure_value("failed", "agent") == 1.0
    assert agent_failure_value("failed", "system") is None
    assert agent_failure_value("failed", "grader") is None
    assert agent_failure_value("void", None) is None
    assert agent_failure_value("unscored", None) is None


@pytest.mark.parametrize(
    ("phase", "code", "regrade", "expected"),
    [
        ("verifier", "verifier_not_scored", False, "grader"),
        ("verifier", "judge_credential_unusable", False, "grader"),
        # The tests image is the grader's; the task's own image is the platform's.
        ("verifier", "task_image_build_failed", False, "grader"),
        ("agent", "task_image_build_failed", False, "system"),
        ("agent", "environment_image_unavailable", False, "system"),
        ("agent", "agent_environment_error", False, "agent"),
        ("agent", "agent_no_model_calls", False, "agent"),
        # A regrade runs no agent, whatever phase it recorded.
        ("agent", "agent_environment_error", True, "grader"),
        ("agent", "task_image_build_failed", True, "grader"),
        # A platform reason stays the platform's at either stage.
        ("verifier", "capacity_unavailable", False, "system"),
        ("agent", "runner_image_stale", True, "system"),
    ],
)
def test_a_failure_is_classed_by_what_the_attempt_recorded(
    phase: str, code: str, regrade: bool, expected: str
):
    """The recorded phase, code and regrade link decide whose failure it was."""
    recorded = {"phase": phase, "code": code, "message": None, "retryable": True}
    assert class_of_failure("failed", code, recorded, regrade=regrade) == expected
    assert class_of_failure("scored", code, recorded, regrade=regrade) is None


@pytest.mark.parametrize("failure", [None, "text", {}])
def test_a_failure_with_no_usable_record_stays_the_agents(failure: Any):
    """An old or malformed payload names no phase, so the job's reason alone decides."""
    assert class_of_failure("failed", None, failure) == "agent"
    assert class_of_failure("failed", "runner_image_stale", failure) == "system"


@pytest.mark.parametrize(
    "code",
    [
        "task_image_build_failed",
        "task_image_build_setup_failed",
        "environment_image_unavailable",
    ],
)
def test_an_image_failure_with_no_job_reason_is_classed_by_its_phase(code: str):
    """A job may record no reason (2 live rows), so the recorded code alone must say
    that no agent ran; in the verifier phase the image was the grader's."""
    agent, verifier = ({"phase": p, "code": code} for p in ("agent", "verifier"))
    assert class_of_failure("failed", None, agent) == "system"
    assert class_of_failure("failed", None, verifier) == "grader"


def test_a_grading_failure_is_still_the_users_to_pay():
    """The statistics rule moves no charge: the payer rule reads the same reasons."""
    for code in ("verifier_not_scored", "task_image_build_failed"):
        assert payer_for(AttemptOutcome.FAILED, code) is Payer.USER


async def test_the_start_pass_queues_each_misclassed_family_once():
    """Families holding a failure stored under another class than its evidence gives are
    queued once each; one stored right, as after the pass, is left alone."""

    def row(name: str, stored: str | None, phase: str, retry_of: UUID | None = None):
        """One failed outcome of family *name* beside its evidence."""
        return SimpleNamespace(
            task_org="org",
            task_name=name,
            failure_class=stored,
            failure_reason="agent_environment_error",
            retry_of_trial_id=retry_of,
            failure={"phase": phase, "code": "agent_environment_error"},
        )

    rows = Rows(
        [
            row("grading", "agent", "verifier"),
            row("grading", "agent", "verifier"),
            row("regrade", "agent", "agent", UUID(int=1)),
            row("unclassed", None, "agent"),
            row("fixed", "grader", "verifier"),
            row("own", "agent", "agent"),
        ]
    )
    queued: list[tuple[str, str]] = []

    class Session:
        """A session answering the one read and noting each queued family."""

        execute = AsyncMock(return_value=rows)

        def add(self, item: Any) -> None:
            """Note the queue row."""
            queued.append((item.task_org, item.task_name))

        @asynccontextmanager
        async def begin(self):
            """One transaction."""
            yield

    @asynccontextmanager
    async def sessions():
        """One stub session."""
        yield Session()

    assert await score_projection.queue_failure_classes(sessions) == 3  # type: ignore[arg-type]
    assert queued == [("org", "grading"), ("org", "regrade"), ("org", "unclassed")]


def test_retry_spend_sums_each_earlier_receipt_once_and_skips_unreadable_ones():
    """Receipts shaped as `usage_by_root` stores them: the counted one is not spend,
    two earlier ones sum, a receipt with no trial id is skipped, a bare one counts."""
    root, a, b = "r", "a", "b"
    receipts: list[dict[str, str | None]] = [
        {"receipt_trial_id": root},
        {"receipt_trial_id": a},
        {"receipt_trial_id": b},
        {"receipt_trial_id": None},
    ]
    measured = {(a, "cost_usd"): 1.0, (b, "cost_usd"): 0.5, (root, "cost_usd"): 9.0}
    assert retry_spend(receipts, root, measured) == {
        "retried_attempts": 2.0,
        "retried:cost_usd": 1.5,
    }
    assert retry_spend([{"receipt_trial_id": root}], root, measured) == {}
