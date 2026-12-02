"""Phase checkpoints allow cancellation commits and fence the final Batch create."""

from datetime import UTC, datetime

import pytest

from ge_api.db.tables import JobSubmission
from ge_core.runner_images import (
    RUNNER_PREPARATION_DEADLINE,
)
from ge_worker.service import _preparation_due


@pytest.mark.parametrize("waited", [None, RUNNER_PREPARATION_DEADLINE])
def test_no_preparation_due_time_without_a_wait_or_past_its_deadline(waited):
    """An image wait with no start or a spent deadline never wakes its row."""
    started = None if waited is None else datetime.now(UTC) - waited
    job = JobSubmission(wait_reason="runner_image", runner_image_started_at=started)
    assert _preparation_due(job) is None
