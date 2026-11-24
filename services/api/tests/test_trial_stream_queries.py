"""Opening a local trial stream and each authorization recheck load the job without its
collections, and the open reads `meta.json` off the event loop."""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import sqlalchemy as sa
from test_trial_stream import (
    CONTRIBUTOR,
    FINAL_TRIAL_ID,
    _stream_job,
    _terminal_stream,
)
from test_trial_stream import client as client  # noqa: F401
from test_trial_stream import stream_task as stream_task  # noqa: F401

from ge_api.db.tables import (
    Job,
    JobModelRoute,
    JobModelTarget,
    JobSubmission,
    Task,
    Trial,
    UserCredential,
)
from ge_api.services.trial_stream import (
    may_continue_trial_stream,
    resolve_trial_stream,
)
from ge_api.testing import as_user
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.market import CredentialSource
from ge_core.ports.model_gateway import GatewayKind


async def _add_trial_row(session, task: Task, job: JobSubmission, trial: Path) -> None:
    """Add the rows a trial UUID resolves through, then clear the session's cache."""
    session.add(Job(job_id=job.job_id, harbor_payload={}, n_total_trials=1))
    session.add(
        Trial(
            trial_id=FINAL_TRIAL_ID,
            job_id=job.job_id,
            trial_name=trial.name,
            task_id=task.task_id,
            task_name=task.qualified_name,
            agent_name="codex",
            submitted_by="dev-contributor",
            credential_source=CredentialSource.UNKNOWN,
            harbor_payload={},
        )
    )
    await session.flush()
    session.expunge_all()


async def _add_model_route(session, job: JobSubmission) -> None:
    """Give the job an OpenRouter model route with one priced target."""
    observed = datetime(2026, 8, 31, tzinfo=UTC)
    credential = UserCredential(
        user_id="dev-contributor",
        provider=CredentialProvider.OPENROUTER,
        kind=CredentialKind.API_KEY,
        label="route",
        secret_ref="file:" + "ab" * 16,
        fingerprint="fp-stream-route",
        hint="sk-or",
    )
    session.add(credential)
    await session.flush()
    session.add(
        JobModelRoute(
            route_id=uuid4(),
            job_id=job.job_id,
            gateway_kind=GatewayKind.DIRECT_OPENROUTER,
            provider=CredentialProvider.OPENROUTER,
            credential_id=credential.credential_id,
            credential_source=CredentialSource.BYO_API_KEY,
            endpoint="https://openrouter.ai/api/v1",
            api_key_env="OPENROUTER_API_KEY",
            base_url_env="OPENROUTER_BASE_URL",
            catalog_observed_at=observed,
            fresh_until=observed + timedelta(hours=1),
            total_estimated_usd=Decimal("0.25"),
            targets=[
                JobModelTarget(
                    ordinal=0,
                    harness_name="codex",
                    provider_model_id="gpt-5.2",
                    harbor_model_name="openrouter/gpt-5.2",
                    input_usd_per_token=Decimal("0.000001"),
                    output_usd_per_token=Decimal("0.000002"),
                    price_observed_at=observed,
                )
            ],
        )
    )


async def _open_local_stream(
    client, session, task, tmp_path, monkeypatch, *, with_route: bool = False
):
    """Stream a running local trial by UUID, recording the statements and the threads
    that read `meta.json`, up to the first `read_steps`."""
    import ge_api.routers.trials as trials_router
    import ge_core.live_trajectory as live_trajectory

    job, trial = await _stream_job(session, task, tmp_path)
    _terminal_stream(job, trial)
    if with_route:
        await _add_model_route(session, job)
    await _add_trial_row(session, task, job, trial)
    statements: list[str] = []
    meta_threads: list[int] = []
    reached: list[bool] = []
    window = threading.Event()
    original_resolve = trials_router.resolve_trial_stream
    original_read_steps = trials_router.read_steps
    original_read_control = live_trajectory._read_control

    def capture(conn, cursor, statement, parameters, context, executemany) -> None:
        """Record each statement issued while the window is open."""
        if window.is_set():
            statements.append(statement)

    async def opening_resolve(*args, **kwargs):
        """Open the window as the route calls `resolve_trial_stream`."""
        window.set()
        return await original_resolve(*args, **kwargs)

    def closing_read_steps(*args, **kwargs):
        """Close the window at the first `read_steps` call."""
        window.clear()
        reached.append(True)
        return original_read_steps(*args, **kwargs)

    def recording_read_control(trial_dir, name, *args, **kwargs):
        """Note the thread of each `meta.json` read inside the window."""
        if window.is_set() and name == "meta.json":
            meta_threads.append(threading.get_ident())
        return original_read_control(trial_dir, name, *args, **kwargs)

    monkeypatch.setattr(trials_router, "resolve_trial_stream", opening_resolve)
    monkeypatch.setattr(trials_router, "read_steps", closing_read_steps)
    monkeypatch.setattr(live_trajectory, "_read_control", recording_read_control)
    bind = session.sync_session.bind
    sa.event.listen(bind, "before_cursor_execute", capture)
    try:
        response = await client.get(
            f"/trials/{FINAL_TRIAL_ID}/stream", headers=as_user("dev-contributor")
        )
    finally:
        sa.event.remove(bind, "before_cursor_execute", capture)
    assert response.status_code == 200, response.text
    assert "event: complete" in response.text
    assert reached
    return SimpleNamespace(statements=statements, meta_threads=meta_threads)


async def test_a_stream_loads_none_of_the_jobs_seven_eager_collections(
    client, session, users, stream_task, tmp_path, monkeypatch
) -> None:
    """At most 6 statements: the job's seven collections (env, credentials, model_route,
    gateway_route, sandbox_images, sandbox_gpus, provider_phases) stay unloaded."""
    opened = await _open_local_stream(
        client, session, stream_task, tmp_path, monkeypatch
    )

    # Six are trial, job, trial by name, gate, quality and phase digests; a collection
    # load would be a seventh, so this bound catches it.
    assert len(opened.statements) <= 6, "\n".join(s[:110] for s in opened.statements)


async def test_opening_a_local_stream_reads_meta_json_off_the_event_loop(
    client, session, users, stream_task, tmp_path, monkeypatch
) -> None:
    """Every `meta.json` read before the first `read_steps` runs on a worker thread."""
    opened = await _open_local_stream(
        client, session, stream_task, tmp_path, monkeypatch
    )

    assert opened.meta_threads
    assert threading.get_ident() not in opened.meta_threads


async def test_a_model_routed_stream_loads_no_route_rows(
    client, session, users, stream_task, tmp_path, monkeypatch
) -> None:
    """A job with a model route and a priced target streams in at most 6 statements."""
    opened = await _open_local_stream(
        client, session, stream_task, tmp_path, monkeypatch, with_route=True
    )

    assert len(opened.statements) <= 6, "\n".join(s[:110] for s in opened.statements)


async def test_the_authorization_recheck_loads_none_of_the_jobs_collections(
    session, users, stream_task, tmp_path
) -> None:
    """`may_continue_trial_stream` takes at most 5 statements for the submitter:
    job, trial, then evidence, gate, quality."""
    job, trial = await _stream_job(session, stream_task, tmp_path)
    _terminal_stream(job, trial)
    await _add_trial_row(session, stream_task, job, trial)
    resolved = await resolve_trial_stream(session, CONTRIBUTOR, str(FINAL_TRIAL_ID))
    assert resolved is not None
    statements: list[str] = []

    def capture(conn, cursor, statement, parameters, context, executemany) -> None:
        """Record each statement the recheck issues."""
        statements.append(statement)

    bind = session.sync_session.bind
    sa.event.listen(bind, "before_cursor_execute", capture)
    try:
        allowed = await may_continue_trial_stream(session, CONTRIBUTOR, resolved)
    finally:
        sa.event.remove(bind, "before_cursor_execute", capture)

    assert allowed
    assert len(statements) <= 5, "\n".join(s[:110] for s in statements)
