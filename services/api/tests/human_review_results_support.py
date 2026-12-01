"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

import sqlalchemy as sa
from human_reviews_support import (
    OWNER,
)

from ge_api.db.tables.human_reviews import HumanReviewCandidate, HumanReviewSample
from ge_api.testing import as_user


async def _save(client, path, opened, outcome, selected, user=OWNER):
    """Save one decision through the reviewer's own route."""
    saved = await client.put(
        path + "/decision",
        json=dict(
            presentation_id=opened["presentation_id"],
            expected_revision=0,
            idempotency_key=f"{outcome}-{user}",
            outcome=outcome,
            selected_candidate_ids=selected,
        ),
        headers=as_user(user),
    )
    assert saved.status_code == 200, saved.text


async def _trial_of(session, candidate_id):
    """The trial whose output a candidate shows."""
    return await session.scalar(
        sa.select(HumanReviewSample.trial_id)
        .join(
            HumanReviewCandidate,
            HumanReviewCandidate.sample_id == HumanReviewSample.sample_id,
        )
        .where(HumanReviewCandidate.candidate_id == candidate_id)
    )


def _counts(preferred, decided, *, review_enabled=True, leading=None):
    """An execution-integrity launch's expected read; with one reviewer, every output
    that reviewer chose leads, so *leading* defaults to having a vote."""
    return dict(
        machine_result_role="execution_integrity",
        review_enabled=review_enabled,
        preferred_count=preferred,
        decided_count=decided,
        leading=preferred > 0 if leading is None else leading,
    )


def _named(trial, **counts):
    """A run as a decision or the winner so far names it."""
    return dict(
        trial_id=str(trial.trial_id),
        agent=trial.agent_name,
        agent_version=trial.agent_version,
        model=trial.model_name,
        **counts,
    )
