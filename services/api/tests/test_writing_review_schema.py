"""Database constraints retain immutable evaluation and artifact comment identity."""

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError

from test_trial_artifacts_api import _task


async def test_task_evaluation_mode_cannot_change_after_insert(session, users):
    """Changing mode requires a new immutable task version."""
    task = await _task(session, name="immutable-evaluation-mode", visibility="private")
    with pytest.raises(DBAPIError, match="task evaluation mode is immutable"):
        async with session.begin_nested():
            await session.execute(
                sa.text(
                    "UPDATE tasks SET evaluation_mode='human_preference' "
                    "WHERE task_id=:task_id"
                ),
                {"task_id": task.task_id},
            )


async def test_artifact_comment_foreign_keys_match_retained_trial_identity(session):
    """The migrated schema binds comments to actual trial and user identifiers."""
    rows = await session.execute(
        sa.text(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conrelid='trial_artifact_comments'::regclass AND contype='f'"
        )
    )
    definitions = [row[0] for row in rows]
    assert any(
        "REFERENCES trials(trial_id) ON DELETE CASCADE" in row for row in definitions
    )
    assert any("REFERENCES users(user_id)" in row for row in definitions)
