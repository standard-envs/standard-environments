"""Publication retries retain immutable identity and a single successor."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from ge_api import cli
from ge_api.db.tables import DatasetPipelineRun
from ge_api.services.dataset_pipelines import PipelineBlocked, resume_run


def test_resume_command_targets_the_original_run() -> None:
    """No operator-supplied catalog path or replacement manifest."""
    key = uuid4()
    args = cli.build_parser().parse_args(["dataset-pipeline-resume", str(key)])
    assert args.run_id == key


@pytest.mark.parametrize(
    "reason",
    [
        "cancelled",
        "identity_conflict",
        "superseded",
        "drift",
        "disabled",
        "no_timer",
        "requester",
    ],
)
async def test_refuse_invalid_automatic_resume(reason, monkeypatch) -> None:
    """Never start a cancelled, stale or permanently invalid publication."""
    from ge_api.services import dataset_pipelines as pipelines

    session, workflow = AsyncMock(), AsyncMock()
    run = DatasetPipelineRun(
        run_id=uuid4(),
        definition_id=uuid4(),
        status="failed",
        stage="publish",
        requested_by="admin",
        error_code="dataset_upload_deferred",
        definition_digest="pin",
        manifest_digest="manifest",
        task_total=8,
        finished_at=datetime.now(UTC),
        retry_at=datetime.now(UTC),
    )
    if reason == "cancelled":
        run.status = "cancelled"
    if reason == "identity_conflict":
        run.error_code = reason
    if reason == "no_timer":
        run.retry_at = None
    session.get.side_effect = [
        run,
        type("Definition", (), {"active": reason != "disabled"})(),
    ]
    session.scalar.side_effect = [
        None,
        uuid4() if reason == "superseded" else run.run_id,
    ]
    monkeypatch.setattr(pipelines, "_definition_contract", lambda _: object())
    monkeypatch.setattr(
        pipelines,
        "definition_digest",
        lambda _: "wrong" if reason == "drift" else "pin",
    )
    with pytest.raises(PipelineBlocked):
        await resume_run(
            session,
            workflow,
            run_id=run.run_id,
            requested_by="other" if reason == "requester" else None,
        )
    workflow.start.assert_not_awaited()
    if reason in ("drift", "disabled"):
        update = session.execute.await_args.args[0]
        assert "started_at IS NULL" in str(update)
        assert "finished_at IS NULL" in str(update)
        assert "resume_of =" in str(update)
        assert "failed" in update.compile().params.values()
        session.commit.assert_awaited_once()


@pytest.mark.parametrize("count", [0, 4])
async def test_manual_and_timer_share_successor(monkeypatch, count) -> None:
    """A lost reply redrives only the durable successor workflow."""
    from ge_api.services import dataset_pipelines as pipelines

    run = DatasetPipelineRun(
        run_id=uuid4(),
        definition_id=uuid4(),
        requested_by="admin",
        stage="publish",
        status="failed",
        error_code="dataset_upload_deferred",
        manifest_digest="manifest",
        task_total=count,
        definition_digest="pin",
        retry_at=datetime.now(UTC),
        finished_at=datetime.now(UTC),
    )
    definition = type("Definition", (), {"active": True})()
    monkeypatch.setattr(pipelines, "_definition_contract", lambda _: object())
    monkeypatch.setattr(pipelines, "definition_digest", lambda _: "pin")
    workflow = AsyncMock()
    successor = DatasetPipelineRun(
        run_id=uuid4(),
        requested_by="admin",
        status="queued",
        resume_of=run.run_id,
        manifest_digest=run.manifest_digest,
        task_total=count,
        retry_attempt=1,
        definition_digest="pin",
        definition_id=run.definition_id,
    )
    successor.workflow_id = f"dataset-publish-{successor.run_id}"
    workflow.start.return_value = successor.workflow_id
    session = AsyncMock()
    session.get.side_effect = [run, definition]
    session.scalar.side_effect = [None, run.run_id, successor]
    first = await resume_run(session, workflow, run_id=run.run_id, requested_by="admin")
    assert first.run_id == successor.run_id
    stmt = session.scalar.await_args.args[0]
    assert stmt.compile().params["envelope_run_id"] == run.run_id
    assert stmt.compile().params["resume_of"] == run.run_id
    session.get.side_effect = [run, definition]
    session.scalar.side_effect = [successor]
    second = await resume_run(session, workflow, run_id=run.run_id, requested_by=None)
    assert first.run_id == second.run_id
    successor.status = "failed"
    session.get.side_effect = [run, definition]
    session.scalar.side_effect = [successor]
    with pytest.raises(PipelineBlocked, match="pipeline") as blocked:
        await resume_run(session, workflow, run_id=run.run_id, requested_by="admin")
    assert blocked.value.reasons == ["successor_failed"]
    assert workflow.start.await_count == 2
    assert all(
        call.kwargs["resume"]["task_total"] == count
        for call in workflow.start.await_args_list
    )
    assert {c.kwargs["run_id"] for c in workflow.start.await_args_list} == {
        successor.run_id
    }
