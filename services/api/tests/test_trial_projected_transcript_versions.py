"""Projected-transcript version and stale-row cases, apart from the large API module."""

from __future__ import annotations

import json
import shutil

from test_trial_projected_transcript_api import (
    MAX_ARTIFACT_BYTES,
    RUNNER,
    _goose_txt,
    _run,
    _task,
    _trajectory_json,
)

from ge_api.testing import as_user


async def test_an_older_stored_projection_survives_its_source_files(
    client, session, users, tmp_path
) -> None:
    """A version-1 row still serves when the trial tree is gone."""

    from ge_api.db.tables import TrialTranscriptProjection

    task = await _task(session, name="goose-old-row")
    trial = await _run(
        session,
        tmp_path,
        task=task,
        agent_name="goose",
        trajectory_step_bytes=MAX_ARTIFACT_BYTES + 1,
    )
    url = f"/trials/{trial.trial_id}/artifacts/projected-transcript"
    first = await client.get(url, headers=as_user(RUNNER))
    assert first.status_code == 200, first.text
    row = await session.get(TrialTranscriptProjection, trial.trial_id)
    assert row is not None
    row.version = 1
    await session.commit()
    shutil.rmtree(_trajectory_json(trial).parents[4])

    second = await client.get(url, headers=as_user(RUNNER))

    assert second.status_code == 200, second.text
    assert second.json() == first.json()


async def test_a_stale_projection_serves_when_the_new_fold_has_no_steps(
    client, session, users, tmp_path
) -> None:
    """The route falls back to a stale row when the source resolves but folds empty."""
    from ge_api.db.tables import TrialTranscriptProjection

    task = await _task(session, name="goose-stale-empty-fold")
    trial = await _run(
        session,
        tmp_path,
        task=task,
        agent_name="goose",
        trajectory_step_bytes=MAX_ARTIFACT_BYTES + 1,
    )
    url = f"/trials/{trial.trial_id}/artifacts/projected-transcript"
    first = await client.get(url, headers=as_user(RUNNER))
    assert first.status_code == 200, first.text
    row = await session.get(TrialTranscriptProjection, trial.trial_id)
    assert row is not None
    row.version = 1
    _goose_txt(trial).write_text(
        json.dumps({"type": "status", "status": "thinking"}) + "\n"
    )
    await session.commit()

    second = await client.get(url, headers=as_user(RUNNER))

    assert second.status_code == 200, second.text
    assert second.json() == first.json()


async def test_an_invisible_trial_with_a_stale_projection_is_still_404(
    client, session, users, tmp_path
) -> None:
    """The fallback cannot expose a stale row to a stranger."""
    from ge_api.db.tables import TrialTranscriptProjection

    task = await _task(session, name="goose-stale-private")
    trial = await _run(
        session,
        tmp_path,
        task=task,
        agent_name="goose",
        trajectory_step_bytes=MAX_ARTIFACT_BYTES + 1,
    )
    url = f"/trials/{trial.trial_id}/artifacts/projected-transcript"
    assert (await client.get(url, headers=as_user(RUNNER))).status_code == 200
    row = await session.get(TrialTranscriptProjection, trial.trial_id)
    assert row is not None
    row.version = 1
    await session.commit()

    response = await client.get(url, headers=as_user("dev-reviewer"))

    assert response.status_code == 404
