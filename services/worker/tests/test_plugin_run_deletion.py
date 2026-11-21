"""Deleted plugin-run recovery: stop late executions and retain cleanup evidence."""

from __future__ import annotations

import pytest
import sqlalchemy as sa
from test_plugin_run_activities import (
    EXECUTION,
    LAUNCHER,
    FakeJobs,
    FakeSecrets,
    _deps,
    _seed,
)
from test_plugin_run_activities import sessions as sessions
from test_plugin_run_activities import store as store

from ge_api.db.tables import Analysis
from ge_core.adapters.cloud_run_jobs import ExecutionState
from ge_core.plugin_exec import PluginResult, result_name, run_files
from ge_worker.plugin_runs import Launched, PluginRunActivities, Seen


async def test_a_finish_clears_the_files_of_an_analysis_deleted_while_it_ran(
    sessions, store, tmp_path
) -> None:
    """Review (PR 928): a cancelled run's container may upload traces after the user
    deleted its analysis, so the finish removes them when no row names the run."""
    analysis_id = await _seed(sessions, store)
    secrets = FakeSecrets()
    deps = _deps(sessions, store, tmp_path, FakeJobs(), secrets)
    async with sessions() as session, session.begin():
        await session.execute(
            sa.delete(Analysis).where(Analysis.analysis_id == analysis_id)
        )
    await deps.named.write(run_files(analysis_id) + "traces/codex.jsonl", b"{}")
    await deps.named.write(result_name(analysis_id), b"{}")

    await PluginRunActivities(deps).finish(
        str(analysis_id), Seen(state=ExecutionState.FAILED)
    )

    assert not await deps.named.exists(run_files(analysis_id) + "traces/codex.jsonl")
    assert not await deps.named.exists(result_name(analysis_id))
    assert secrets.deleted == [f"ge-plugin-{analysis_id}"]


async def test_finish_waits_for_a_stopping_execution_before_cleaning_deleted_files(
    sessions, store, tmp_path
) -> None:
    """Cancellation acknowledgment is not terminal: retry cleanup after late uploads."""
    analysis_id = await _seed(sessions, store)
    jobs = FakeJobs()
    deps = _deps(sessions, store, tmp_path, jobs, FakeSecrets())
    activities = PluginRunActivities(deps)
    launched = Launched(execution=EXECUTION, secret_version="", secret_ref="")
    async with sessions() as session, session.begin():
        await session.execute(
            sa.delete(Analysis).where(Analysis.analysis_id == analysis_id)
        )

    async def still_stopping(name: str) -> None:
        """Acknowledge cancellation while the execution still writes its trace."""
        jobs.cancelled.append(name)

    jobs.cancel = still_stopping
    with pytest.raises(RuntimeError, match="still stopping"):
        await activities.finish(
            str(analysis_id), Seen(state=ExecutionState.FAILED), launched
        )

    await deps.named.write(run_files(analysis_id) + "late.jsonl", b"late trace")
    jobs.state = ExecutionState.CANCELLED
    await activities.finish(
        str(analysis_id), Seen(state=ExecutionState.FAILED), launched
    )
    assert not await deps.named.exists(run_files(analysis_id) + "late.jsonl")


async def test_finish_recovers_execution_after_launch_result_and_analysis_are_gone(
    sessions, store, tmp_path
) -> None:
    """A deleted run retains its handle when the launch reply is lost."""
    from ge_api.db.tables import DeletedAnalysisRun

    analysis_id = await _seed(sessions, store)
    jobs, secrets = FakeJobs(), FakeSecrets()
    deps = _deps(sessions, store, tmp_path, jobs, secrets)
    activities = PluginRunActivities(deps)
    await activities.launch(str(analysis_id), "cas:x/y")
    async with sessions() as session, session.begin():
        row = await session.get(Analysis, analysis_id)
        session.add(
            DeletedAnalysisRun(
                analysis_id=analysis_id,
                deleted_by=LAUNCHER,
                execution=row.execution,
                deployment=row.deployment,
                status="cancelled",
            )
        )
        await session.delete(row)
    await deps.named.write(run_files(analysis_id) + "trace.jsonl", b"trace")

    await activities.finish(str(analysis_id), Seen(state=ExecutionState.FAILED), None)
    assert jobs.cancelled == [EXECUTION]
    assert not await deps.named.exists(run_files(analysis_id) + "trace.jsonl")


@pytest.mark.parametrize("cancel_outage", [False, True])
async def test_a_launch_finishing_after_delete_retains_its_handle(
    sessions, store, tmp_path, cancel_outage
) -> None:
    """Deletion during startup preserves recovery when the launch reply is lost."""
    from ge_api.db.tables import DeletedAnalysisRun

    analysis_id = await _seed(sessions, store)
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = PluginRunActivities(_deps(sessions, store, tmp_path, jobs, secrets))
    start = jobs.run

    async def delete_during_start(
        env, *, timeout_seconds, record, lane="cloud-run", resources=None, user_id=None
    ):
        """Delete the analysis while Cloud Run creates its execution."""
        async with sessions() as session, session.begin():
            row = await session.get(Analysis, analysis_id)
            session.add(
                DeletedAnalysisRun(
                    analysis_id=analysis_id,
                    deleted_by=LAUNCHER,
                    deployment=row.deployment,
                    status="cancelled",
                )
            )
            await session.delete(row)
        return await start(env, timeout_seconds=timeout_seconds, record=record)

    jobs.run = delete_during_start
    cancel = jobs.cancel
    if cancel_outage:
        from unittest.mock import AsyncMock

        jobs.cancel = AsyncMock(side_effect=RuntimeError("cancel unavailable"))
        from temporalio.exceptions import ApplicationError

        with pytest.raises(ApplicationError, match="cancel unavailable") as failure:
            await activities.launch(str(analysis_id), "cas:x/y")
        recovered = Launched.model_validate(failure.value.details[0])
        assert recovered.execution == EXECUTION
        assert recovered.secret_version
        assert recovered.secret_ref
    else:
        launched = await activities.launch(str(analysis_id), "cas:x/y")
        assert launched.execution == EXECUTION
    jobs.cancel = cancel
    async with sessions() as session:
        audit = await session.get(DeletedAnalysisRun, analysis_id)
        assert audit.execution == EXECUTION
    jobs.cancelled.clear()
    await activities.finish(str(analysis_id), Seen(state=ExecutionState.FAILED), None)
    assert jobs.cancelled == [EXECUTION]


async def test_deleted_run_preserves_foreign_deployment_guard(
    sessions, store, tmp_path
) -> None:
    """A deleted row does not give another deployment authority over its execution."""
    from uuid import uuid4

    from ge_api.db.tables import DeletedAnalysisRun

    analysis_id = uuid4()
    async with sessions() as session, session.begin():
        session.add(
            DeletedAnalysisRun(
                analysis_id=analysis_id,
                deleted_by=LAUNCHER,
                deployment="another-stack",
                execution=EXECUTION,
                status="cancelled",
            )
        )
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = PluginRunActivities(_deps(sessions, store, tmp_path, jobs, secrets))
    await activities.finish(str(analysis_id), Seen(state=ExecutionState.FAILED), None)
    assert jobs.cancelled == [] and secrets.deleted == []


async def test_deleted_finish_keeps_late_report_tree_for_manual_cleanup(
    sessions, store, tmp_path
) -> None:
    """Late result roots survive deletion of named run files even without a live row."""
    from ge_api.db.tables import AnalysisUsageFinalization, DeletedAnalysisTree

    analysis_id = await _seed(sessions, store)
    deps = _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets())
    async with sessions() as session, session.begin():
        await session.execute(
            sa.delete(Analysis).where(Analysis.analysis_id == analysis_id)
        )
    digest = "sha256:" + "a" * 64
    await deps.named.write(
        result_name(analysis_id),
        PluginResult(
            exit_code=0, report=digest, usage={"input_tokens": 12, "output_tokens": 3}
        )
        .model_dump_json()
        .encode(),
    )
    await PluginRunActivities(deps).finish(
        str(analysis_id), Seen(state=ExecutionState.SUCCEEDED)
    )
    async with sessions() as session:
        assert await session.get(DeletedAnalysisTree, digest) is not None
        usage = await session.get(AnalysisUsageFinalization, analysis_id)
        assert usage is not None
        assert (usage.input_tokens, usage.cached_input_tokens, usage.output_tokens) == (
            12,
            None,
            3,
        )
    assert not await deps.named.exists(result_name(analysis_id))


@pytest.mark.parametrize("credential_change", [None, "revoked", "replaced"])
async def test_deleted_run_preserves_a_refreshed_sign_in(
    sessions, store, tmp_path, credential_change
):
    """Deleted runs keep rotations without overwriting changed credentials."""
    import json
    from datetime import UTC, datetime

    from test_cli_model_listing import _codex_auth

    from ge_api.db.tables import DeletedAnalysisRun, UserCredential
    from ge_core.models.credential import CredentialKind

    analysis_id = await _seed(
        sessions,
        store,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret=_codex_auth("rt-seeded"),
    )
    jobs, secrets = FakeJobs(), FakeSecrets()
    deps = _deps(sessions, store, tmp_path, jobs, secrets)
    activities = PluginRunActivities(deps)
    launched = await activities.launch(str(analysis_id), "cas:x/y")
    secrets.versions[f"ge-plugin-{analysis_id}"].append(
        _codex_auth("rt-rotated-by-cli").encode()
    )
    async with sessions() as session, session.begin():
        row = await session.get(Analysis, analysis_id)
        credential_id = row.credential_id
        session.add(
            DeletedAnalysisRun(
                analysis_id=analysis_id,
                deleted_by=LAUNCHER,
                status="cancelled",
                agent=row.agent,
                execution=row.execution,
                deployment=row.deployment,
            )
        )
        await session.delete(row)
        credential = await session.get(UserCredential, credential_id)
        if credential_change == "revoked":
            credential.revoked_at = datetime.now(UTC)
        elif credential_change == "replaced":
            credential.secret_ref = await store.put(_codex_auth("rt-manually-replaced"))
        expected_ref = credential.secret_ref
    await activities.finish(
        str(analysis_id), Seen(state=ExecutionState.FAILED), launched
    )
    async with sessions() as session:
        credential = await session.get(UserCredential, credential_id)
        if credential_change:
            assert credential.secret_ref == expected_ref
        else:
            assert credential.secret_ref != launched.secret_ref
            stored = json.loads(await store.get(credential.secret_ref))
            assert stored["tokens"]["refresh_token"] == "rt-rotated-by-cli"
    assert secrets.deleted == [f"ge-plugin-{analysis_id}"]


@pytest.mark.parametrize(
    "deleted,failure",
    [
        (True, "running"),
        (True, "status"),
        (True, "cancel"),
        (True, "secret-read"),
        (True, "result"),
        (True, "rotation"),
        (True, "cleanup"),
        (False, "result"),
        (False, "rotation"),
        (False, "filing"),
    ],
)
async def test_finish_retry_preserves_rotation_material(
    sessions, store, tmp_path, monkeypatch, deleted, failure
):
    """A failed finish retains the sign-in until its retry publishes and cleans up."""
    import json
    from unittest.mock import AsyncMock

    from test_cli_model_listing import _codex_auth

    from ge_api.db.tables import DeletedAnalysisRun, UserCredential
    from ge_core.models.credential import CredentialKind
    from ge_worker import plugin_runs

    analysis_id = await _seed(
        sessions,
        store,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret=_codex_auth("rt-seeded"),
    )
    jobs, secrets = FakeJobs(), FakeSecrets()
    deps = _deps(sessions, store, tmp_path, jobs, secrets)
    activities = PluginRunActivities(deps)
    launched = await activities.launch(str(analysis_id), "cas:x/y")
    secret_id = f"ge-plugin-{analysis_id}"
    secrets.versions[secret_id].append(_codex_auth("rt-rotated-by-cli").encode())
    async with sessions() as session, session.begin():
        row = await session.get(Analysis, analysis_id)
        credential_id = row.credential_id
        if deleted:
            session.add(
                DeletedAnalysisRun(
                    analysis_id=analysis_id,
                    deleted_by=LAUNCHER,
                    status="cancelled",
                    agent=row.agent,
                    execution=row.execution,
                    deployment=row.deployment,
                )
            )
            await session.delete(row)
    targets = {
        "status": (jobs, "get"),
        "cancel": (jobs, "cancel"),
        "secret-read": (secrets, "read_secret_version"),
        "result": (plugin_runs, "read_plugin_result"),
        "rotation": (plugin_runs, "publish_rotated_sign_in"),
        "cleanup": (deps.named, "delete_prefix"),
        "filing": (plugin_runs, "file_plugin_result"),
    }
    with monkeypatch.context() as patch:
        if failure == "running":
            patch.setattr(jobs, "cancel", AsyncMock())
        else:
            target, name = targets[failure]
            patch.setattr(
                target, name, AsyncMock(side_effect=RuntimeError("retryable outage"))
            )
        with pytest.raises(RuntimeError):
            await activities.finish(
                str(analysis_id), Seen(state=ExecutionState.FAILED), launched
            )
    assert secrets.deleted == []
    assert secret_id in secrets.versions
    await activities.finish(
        str(analysis_id), Seen(state=ExecutionState.FAILED), launched
    )
    async with sessions() as session:
        credential = await session.get(UserCredential, credential_id)
        stored = json.loads(await store.get(credential.secret_ref))
        assert stored["tokens"]["refresh_token"] == "rt-rotated-by-cli"
    assert secrets.deleted == [secret_id]
    if failure == "secret-read":
        await activities.finish(
            str(analysis_id), Seen(state=ExecutionState.FAILED), launched
        )
        assert secrets.deleted == [secret_id, secret_id]


@pytest.mark.parametrize("cancel_fails", [False, True])
@pytest.mark.parametrize("interrupted", [False, True])
@pytest.mark.parametrize("cleanup_interrupted", [False, True])
async def test_recording_failure_retains_handle_until_terminal_cleanup(
    sessions, store, tmp_path, cancel_fails, interrupted, cleanup_interrupted
):
    """A failed handle commit carries cleanup metadata even when cancellation fails."""
    import asyncio

    from sqlalchemy.orm import Session
    from temporalio.exceptions import ApplicationError

    from ge_api.db.tables import DeletedAnalysisRun

    key = await _seed(sessions, store)
    jobs, secrets = FakeJobs(), FakeSecrets()
    deps = _deps(sessions, store, tmp_path, jobs, secrets)
    activities = PluginRunActivities(deps)

    def fail_recording(session):
        """Fail only the transaction trying to retain the started execution."""
        if any(
            isinstance(row, Analysis) and row.execution == EXECUTION
            for row in session.dirty
        ):
            if interrupted:
                raise asyncio.CancelledError("recording cancelled")
            raise RuntimeError("recording failed")

    cancel_calls = 0

    async def pending_cancel(name):
        """Interrupt the first cleanup request without proving execution stopped."""
        nonlocal cancel_calls
        cancel_calls += 1
        if cleanup_interrupted and cancel_calls == 1:
            asyncio.current_task().cancel("cleanup interrupted")
            await asyncio.sleep(0)
        if cancel_fails:
            raise RuntimeError("cancellation unavailable")

    jobs.cancel = pending_cancel
    # Ahead of the score projector's before_commit, whose reads flush the dirty row.
    sa.event.listen(Session, "before_commit", fail_recording, insert=True)
    try:
        with pytest.raises(ApplicationError, match="recording") as failure:
            await activities.launch(str(key), "cas:x/y")
    finally:
        sa.event.remove(Session, "before_commit", fail_recording)
    from ge_worker.plugin_runs import STARTED_CANCELLED, STARTED_FAILURE

    assert failure.value.type == (
        STARTED_CANCELLED if interrupted or cleanup_interrupted else STARTED_FAILURE
    )
    assert failure.value.non_retryable
    launched = Launched.model_validate(failure.value.details[0])
    assert launched.execution == EXECUTION
    if cleanup_interrupted:
        assert "cleanup interrupted" in str(failure.value)
    elif cancel_fails:
        assert "cancellation unavailable" in str(failure.value)
    async with sessions() as session, session.begin():
        row = await session.get(Analysis, key)
        session.add(
            DeletedAnalysisRun(
                analysis_id=key,
                deleted_by=LAUNCHER,
                status="cancelled",
                deployment=row.deployment,
            )
        )
        await session.delete(row)
    await deps.named.write(
        result_name(key), PluginResult(exit_code=0).model_dump_json().encode()
    )
    with pytest.raises(RuntimeError, match="cancellation unavailable|still stopping"):
        await activities.finish(str(key), Seen(state=ExecutionState.FAILED), launched)
    assert await deps.named.exists(result_name(key))
    assert not secrets.deleted

    jobs.cancel = FakeJobs.cancel.__get__(jobs)
    await activities.finish(str(key), Seen(state=ExecutionState.FAILED), launched)
    assert not await deps.named.exists(result_name(key))
    assert secrets.deleted == [f"ge-plugin-{key}"]
