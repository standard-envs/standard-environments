"""Artifact resolution carries safe step metadata without a second trial read."""

import re
from pathlib import Path

import pytest
import sqlalchemy as sa
from test_trial_artifacts_api import RUNNER, STRANGER, _run, _task, _write_output_file

from ge_api.services import trial_artifacts
from ge_api.testing import as_user
from ge_core.evaluation import EvaluationMode
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role


@pytest.mark.parametrize("mode", list(EvaluationMode))
@pytest.mark.parametrize("detach", [False, True], ids=["local", "detached-before-io"])
async def test_resolution_carries_final_step_before_storage_io(
    session, users, tmp_path, monkeypatch, mode, detach
):
    """The authorized scalar survives the session release used by stored lanes."""
    task = await _task(
        session,
        name="resolved-final-step",
        visibility=TaskVisibility.BENCHMARK,
        evaluation_mode=mode,
    )
    trial = await _run(session, tmp_path, task=task)
    trial.harbor_payload = {
        "step_results": [{"step_name": "z-first"}, {"step_name": "a-final"}],
        "config": {"secret_control_state": "must not be retained on the resolution"},
    }
    await session.flush()
    real_locate = trial_artifacts.locate_trial_artifacts

    async def locate_then_detach(session, trial, **kwargs):
        """Mirror stored resolution releasing ORM state before returning its tree."""
        resolved = await real_locate(session, trial, **kwargs)
        if detach:
            session.expire(trial, ["harbor_payload"])
            session.expunge(trial)
        return resolved

    monkeypatch.setattr(trial_artifacts, "locate_trial_artifacts", locate_then_detach)
    resolved = await trial_artifacts.resolve_trial_artifacts(
        session, Principal(user_id=STRANGER, role=Role.CONTRIBUTOR), trial.trial_id
    )
    assert resolved is not None
    try:
        assert resolved.final_step_name == "a-final"
        assert not hasattr(resolved, "harbor_payload")
    finally:
        await resolved.aclose()


@pytest.mark.parametrize("mode", list(EvaluationMode))
@pytest.mark.parametrize("viewer", [RUNNER, STRANGER], ids=["owner", "redacted"])
async def test_artifact_listing_uses_one_authorized_trial_read(
    client, session, users, tmp_path, engine, mode, viewer
):
    """One trial read supplies both artifact authorization and final-step metadata."""
    task = await _task(
        session,
        name="one-artifact-trial-read",
        visibility=TaskVisibility.BENCHMARK,
        evaluation_mode=mode,
    )
    trial = await _run(session, tmp_path, task=task)
    trial.harbor_payload = {
        "step_results": [{"step_name": "z-first"}, {"step_name": "a-final"}]
    }
    await session.flush()
    _write_output_file(Path(str(trial.trial_uri).removeprefix("file://")))
    session.info["score_projector"] = False
    statements: list[str] = []

    def capture_statement(
        _connection, _cursor, statement, _parameters, _context, _many
    ):
        """Count trial reads without retaining or displaying bind values."""
        statements.append(statement)

    sa.event.listen(engine.sync_engine, "before_cursor_execute", capture_statement)
    try:
        response = await client.get(
            f"/trials/{trial.trial_id}/artifacts", headers=as_user(viewer)
        )
    finally:
        sa.event.remove(engine.sync_engine, "before_cursor_execute", capture_statement)
    assert response.status_code == 200, response.text
    assert all(row["final_step_name"] == "a-final" for row in response.json())
    trial_reads = [
        statement
        for statement in statements
        if re.search(r"\bFROM trials\b", statement)
    ]
    assert len(trial_reads) == 1, (
        f"Expected one authorized trial read; observed {len(trial_reads)}"
    )
