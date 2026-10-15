"""445: a batch lane's live trial streams from its bucket and the database; the
API never needs the worker's disk, and the worker does nothing for a preview."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa

from ge_api.db.tables import Job, JobSubmission, Task, Trial
from ge_api.services.bundles import ingest_bundle
from ge_api.services.job_log_redaction import record_job_log_redaction_context
from ge_api.testing import as_user, write_bundle
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.gcp_batch.objects import LocalNamedObjectStore
from ge_core.live_relay import LiveRelayPush
from ge_core.live_trajectory import (
    LiveStepBatch,
    LiveStreamMeta,
    LiveStreamState,
    LiveTailCursor,
    append_step_batch,
    make_stream_ref,
    write_meta,
)
from ge_core.models.market import CredentialSource
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

CONTRIBUTOR = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
TRIAL_NAME = "widget__live"
SECRET = "opaque-subscription-token-445"


@pytest.fixture
async def client(api_app, session):
    """As `test_trial_stream.client`: the stream's own sessions must see this
    test's uncommitted rows, so they share the fixture session."""
    import httpx

    class _SameSessionScope:
        async def __aenter__(self):
            return session

        async def __aexit__(self, *exc) -> None:
            return None

    api_app.state.sessionmaker = lambda: _SameSessionScope()
    transport = httpx.ASGITransport(app=api_app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http_client:
        yield http_client


@pytest.fixture
async def stream_task(session, users, bundle_storage, tmp_path) -> Task:
    result = await ingest_bundle(
        session, bundle_storage, CONTRIBUTOR, write_bundle(tmp_path / "bundle")
    )
    return result.task


class _Vm:
    """The agent VM's side, as production runs it: Harbor's tree on the VM's disk,
    `LiveRelayPush.sync` to the bucket each tick, the tree shipped by digest."""

    def __init__(self, tmp_path: Path, job_id: UUID) -> None:
        self.job_id = job_id
        self.tree = tmp_path / "vm"
        self.output = self.tree / "jobs" / str(job_id)
        self.trial = self.output / TRIAL_NAME
        (self.trial / "agent").mkdir(parents=True)
        self.store = LocalNamedObjectStore(tmp_path / "relay-bucket")
        self.bucket = LocalFileStorage(tmp_path / "lane-bucket")
        self._push = LiveRelayPush(self.store, job_id=job_id, phase="agent")

    async def step(self, step_id: int, message: str) -> None:
        stream_ref = make_stream_ref(self.job_id, TRIAL_NAME)
        append_step_batch(
            self.trial,
            LiveStepBatch(
                stream_ref=stream_ref,
                cursor=LiveTailCursor(
                    source="agent/codex.txt",
                    device=1,
                    inode=2,
                    offset=step_id * 100,
                    checkpoint_sha256=f"sha256:{'a' * 64}",
                    event_count=step_id,
                ),
                steps=[
                    {
                        "step_id": step_id,
                        "timestamp": None,
                        "source": "agent",
                        "message": message,
                    }
                ],
                last_step_id=step_id,
                model_name="gpt-5.2",
            ),
        )
        write_meta(
            self.trial,
            LiveStreamMeta(
                stream_ref=stream_ref,
                trial_name=TRIAL_NAME,
                agent_name="codex",
                model_name="gpt-5.2",
                state=LiveStreamState.RUNNING,
                last_step_id=step_id,
            ),
        )
        await self._push.sync(self.output)

    def retry(self) -> None:
        """A Spot retry: a fresh VM disk and push process, the same bucket."""
        import shutil

        shutil.rmtree(self.trial / ".ge-live")
        self._push = LiveRelayPush(self.store, job_id=self.job_id, phase="agent")

    async def die_before_a_step(self) -> None:
        """450: the replacement VM publishes fresh meta then dies -- no step
        batch of its own ever reaches the bucket."""
        write_meta(
            self.trial,
            LiveStreamMeta(
                stream_ref=make_stream_ref(self.job_id, TRIAL_NAME),
                trial_name=TRIAL_NAME,
                agent_name="codex",
                model_name="gpt-5.2",
                state=LiveStreamState.RUNNING,
                last_step_id=0,
            ),
        )
        await self._push.sync(self.output)

    async def ship(self, job: JobSubmission, steps: list[dict]) -> None:
        """Harbor's own trajectory, unscrubbed, then the phase upload's handle."""
        (self.trial / "agent" / "trajectory.json").write_text(
            json.dumps({"schema_version": "ATIF-v1.7", "steps": steps})
        )
        (self.output / "result.json").write_text("{}")
        shipped = await self.bucket.put_dir_layered(self.tree)
        job.external_ref = json.dumps(
            {
                "bucket": "ge-dev-batch",
                "project": "ge-dev",
                "phase": "agent",
                "agent": {"output_digest": shipped.digest},
            }
        )


async def _batch_job(session, api_app, task: Task, tmp_path: Path):
    job_id = uuid4()
    job = JobSubmission(
        job_id=job_id,
        task_id=task.task_id,
        env=[],
        credentials=[],
        submitted_by="dev-contributor",
        status=RunStatus.RUNNING,
        environment="gcpbatch",
        harbor_job_config={},
        # The worker's run folder: named in the row, and never created here.
        output_dir=str(tmp_path / "worker" / "runs" / str(job_id) / "grader"),
        external_ref=json.dumps({"bucket": "ge-dev-batch", "project": "ge-dev"}),
    )
    session.add(job)
    await session.flush()
    vm = _Vm(tmp_path, job_id)

    async def live_relay_store(job, phase: str):
        assert phase == "agent"
        return vm.store

    async def lane_output_storage(job, phase: str):
        return vm.bucket

    api_app.state.live_relay_store = live_relay_store
    api_app.state.lane_output_storage = lane_output_storage
    return job, vm


@pytest.fixture(autouse=True)
def _unwire(api_app):
    yield
    for name in ("live_relay_store", "lane_output_storage"):
        if hasattr(api_app.state, name):
            delattr(api_app.state, name)


async def _finish(session, job: JobSubmission, task: Task) -> UUID:
    """Ingest's committed shape: the job is terminal and its trial has a row."""
    trial_id = uuid4()
    session.add(Job(job_id=job.job_id, harbor_payload={}, n_total_trials=1))
    session.add(
        Trial(
            trial_id=trial_id,
            job_id=job.job_id,
            trial_name=TRIAL_NAME,
            task_name=task.name,
            agent_name="codex",
            credential_source=CredentialSource.UNKNOWN,
            harbor_payload={},
        )
    )
    job.status = RunStatus.SUCCEEDED
    await session.flush()
    return trial_id


async def test_a_finished_batch_trial_streams_from_the_bucket_with_no_run_folder(
    client, session, api_app, users, stream_task, tmp_path
) -> None:
    job, vm = await _batch_job(session, api_app, stream_task, tmp_path)
    await vm.step(1, "preview one")
    await vm.step(2, "preview two")
    await record_job_log_redaction_context(
        session, api_app.state.services.secrets, job.job_id, [SECRET]
    )
    await vm.ship(
        job,
        [
            {"step_id": 1, "source": "agent", "message": f"final answer {SECRET}"},
        ],
    )
    trial_id = await _finish(session, job, stream_task)
    stream_ref = make_stream_ref(job.job_id, TRIAL_NAME)

    response = await client.get(
        f"/trials/{stream_ref}/stream", headers=as_user("dev-contributor")
    )

    assert response.status_code == 200, response.text
    events = response.text
    assert events.index('"message":"preview one"') < events.index("preview two")
    assert events.count("id: 1\n") == 1 and events.count("id: 2\n") == 1
    assert "event: complete" in events
    assert f'"trial_id":"{trial_id}"' in events
    # The VM never seals: the final document is the shipped tree's, scrubbed here.
    assert "final answer" in events and SECRET not in events
    assert not (tmp_path / "worker").exists()


async def test_a_viewer_past_a_retried_vms_steps_is_reset_and_shown_the_retry(
    client, session, api_app, users, stream_task, tmp_path
) -> None:
    """448: a viewer at step 3 got none of a Spot retry's steps 1-3. The stream
    now says `reset` first, because the client refuses an id at or below its cursor."""
    job, vm = await _batch_job(session, api_app, stream_task, tmp_path)
    for step_id in (1, 2, 3):
        await vm.step(step_id, f"first execution {step_id}")
    vm.retry()
    for step_id in (1, 2):
        await vm.step(step_id, f"retry {step_id}")
    await vm.ship(job, [{"step_id": 1, "source": "agent", "message": "final"}])
    await _finish(session, job, stream_task)

    response = await client.get(
        f"/trials/{make_stream_ref(job.job_id, TRIAL_NAME)}/stream",
        headers={**as_user("dev-contributor"), "Last-Event-ID": "3"},
    )

    assert response.status_code == 200, response.text
    events = response.text
    assert "first execution" not in events
    assert events.count("event: reset\n") == 1
    assert events.index("event: reset\n") < events.index('"message":"retry 1"')
    assert events.index('"message":"retry 1"') < events.index('"message":"retry 2"')
    assert events.count("id: 1\n") == 1 and events.count("id: 2\n") == 1
    assert "event: complete" in events


async def test_a_dead_retry_resets_a_viewer_to_an_empty_preview_not_the_first_run(
    client, session, api_app, users, stream_task, tmp_path
) -> None:
    """450: the retry dies before a step, so no step-1 batch exists; the viewer
    at step 3 still gets `reset` and nothing after it."""
    job, vm = await _batch_job(session, api_app, stream_task, tmp_path)
    for step_id in (1, 2, 3):
        await vm.step(step_id, f"first execution {step_id}")
    vm.retry()
    await vm.die_before_a_step()
    await vm.ship(job, [])
    await _finish(session, job, stream_task)

    response = await client.get(
        f"/trials/{make_stream_ref(job.job_id, TRIAL_NAME)}/stream",
        headers={**as_user("dev-contributor"), "Last-Event-ID": "3"},
    )

    assert response.status_code == 200, response.text
    events = response.text
    assert "first execution" not in events
    assert events.count("event: reset\n") == 1
    assert "event: step\n" not in events
    assert "event: complete" in events


async def test_a_resumed_bucket_stream_repeats_nothing(
    client, session, api_app, users, stream_task, tmp_path
) -> None:
    job, vm = await _batch_job(session, api_app, stream_task, tmp_path)
    for step_id in (1, 2, 3):
        await vm.step(step_id, f"preview {step_id}")
    await vm.ship(job, [{"step_id": 1, "source": "agent", "message": "final"}])
    await _finish(session, job, stream_task)

    response = await client.get(
        f"/trials/{make_stream_ref(job.job_id, TRIAL_NAME)}/stream",
        headers={**as_user("dev-contributor"), "Last-Event-ID": "2"},
    )

    assert response.status_code == 200, response.text
    assert "id: 1\n" not in response.text and "id: 2\n" not in response.text
    assert response.text.count("id: 3\n") == 1


async def test_a_running_bucket_stream_delivers_a_later_push_then_closes(
    client, session, api_app, users, stream_task, tmp_path, monkeypatch
) -> None:
    from ge_api.routers import trials as trials_router

    monkeypatch.setattr(trials_router, "_RELAY_POLL_SECONDS", 0.01)
    job, vm = await _batch_job(session, api_app, stream_task, tmp_path)
    await vm.step(1, "preview one")
    polls = 0
    read_database = trials_router.relay_stream_meta

    async def between_polls(*args, **kwargs):
        """The world moving while the stream is open: the VM pushes, then ingest
        commits. Run inside the poll so the shared test session is never raced."""
        nonlocal polls
        polls += 1
        if polls == 1:
            await vm.step(2, "preview two")
        elif polls == 2:
            await vm.ship(job, [{"step_id": 1, "source": "agent", "message": "final"}])
            await _finish(session, job, stream_task)
        return await read_database(*args, **kwargs)

    monkeypatch.setattr(trials_router, "relay_stream_meta", between_polls)

    response = await client.get(
        f"/trials/{make_stream_ref(job.job_id, TRIAL_NAME)}/stream",
        headers=as_user("dev-contributor"),
    )

    text = response.text
    assert response.status_code == 200, text
    assert text.index("preview one") < text.index("preview two")
    assert text.count("id: 1\n") == 1 and text.count("id: 2\n") == 1
    assert '"state":"running"' in text
    assert text.index("preview two") < text.index("event: complete")
    assert '"message":"final"' in text


async def test_a_bucket_stream_is_private_to_the_run_owner(
    client, session, api_app, users, stream_task, tmp_path
) -> None:
    job, vm = await _batch_job(session, api_app, stream_task, tmp_path)
    await vm.step(1, "preview one")

    response = await client.get(
        f"/trials/{make_stream_ref(job.job_id, TRIAL_NAME)}/stream",
        headers=as_user("dev-reviewer"),
    )

    assert response.status_code == 404


async def test_a_job_read_finds_its_live_trials_in_the_bucket(
    client, session, api_app, users, stream_task, tmp_path
) -> None:
    job, vm = await _batch_job(session, api_app, stream_task, tmp_path)
    await vm.step(1, "preview one")

    response = await client.get(
        f"/jobs/{job.job_id}", headers=as_user("dev-contributor")
    )

    assert response.status_code == 200, response.text
    assert response.json()["live_trial_ids"] == [
        make_stream_ref(job.job_id, TRIAL_NAME)
    ]
    assert not (tmp_path / "worker").exists()


async def test_a_job_read_survives_a_bucket_that_fails_mid_listing(
    client, session, api_app, users, stream_task, tmp_path
) -> None:
    """PR 441 review: the job read is polled every second, so a transport failure
    listing live trials lists none and must not fail the read."""
    job, _vm = await _batch_job(session, api_app, stream_task, tmp_path)
    closed: list[bool] = []

    class _FailingStore:
        async def read_prefix(self, _name: str, _max_bytes: int) -> bytes:
            raise RuntimeError("503 backend error")

        async def close(self) -> None:
            closed.append(True)

    async def live_relay_store(job, phase: str):
        return _FailingStore()

    api_app.state.live_relay_store = live_relay_store

    response = await client.get(
        f"/jobs/{job.job_id}", headers=as_user("dev-contributor")
    )

    assert response.status_code == 200, response.text
    assert response.json()["live_trial_ids"] == []
    assert closed == [True]


async def test_a_batch_job_that_pushed_nothing_still_answers_from_its_shipped_tree(
    client, session, api_app, users, stream_task, tmp_path
) -> None:
    """A job from before the relay (or one whose live objects aged out) has no
    pushed meta; that is "no live stream", never a server error."""
    job, _vm = await _batch_job(session, api_app, stream_task, tmp_path)

    response = await client.get(
        f"/trials/{make_stream_ref(job.job_id, TRIAL_NAME)}/stream",
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 404


async def test_a_bucket_stream_stops_when_a_draft_editor_is_revoked(
    client, session, api_app, users, stream_task, tmp_path, monkeypatch
) -> None:
    """The bucket loop asks the same question the file loop does on every pass;
    a running stream with no revocation would never end (the test would time out)."""
    import dataclasses

    from ge_api.routers import trials as trials_router
    from ge_api.services.trial_stream_auth_cache import TrialStreamAuthorizationCache

    monkeypatch.setattr(trials_router, "_RELAY_POLL_SECONDS", 0.01)
    api_app.state.trial_stream_authorization_cache = TrialStreamAuthorizationCache(
        ttl_seconds=0
    )
    job, vm = await _batch_job(session, api_app, stream_task, tmp_path)
    await vm.step(1, "preview one")
    resolve = trials_router.resolve_trial_stream
    checks = 0

    async def as_a_draft_gate(*args, **kwargs):
        resolved = await resolve(*args, **kwargs)
        return dataclasses.replace(resolved, draft_id=uuid4())

    async def editor_until_the_second_check(*_args) -> bool:
        nonlocal checks
        checks += 1
        if checks == 2:
            await vm.step(2, "pushed after revocation")
        return checks < 2

    monkeypatch.setattr(trials_router, "resolve_trial_stream", as_a_draft_gate)
    monkeypatch.setattr(
        trials_router, "may_continue_trial_stream", editor_until_the_second_check
    )
    try:
        response = await client.get(
            f"/trials/{make_stream_ref(job.job_id, TRIAL_NAME)}/stream",
            headers=as_user("dev-contributor"),
        )
    finally:
        del api_app.state.trial_stream_authorization_cache

    assert response.status_code == 200
    assert "preview one" in response.text
    assert "pushed after revocation" not in response.text
    assert "event: complete" not in response.text


async def test_a_bucket_trajectory_with_no_exact_scrub_is_refused_not_served(
    client, session, api_app, users, stream_task, tmp_path, monkeypatch
) -> None:
    from ge_api.services import trial_stream

    async def unavailable(*_args):
        raise ValueError("bound credential is unavailable")

    monkeypatch.setattr(trial_stream, "credential_scrubber", unavailable)
    job, vm = await _batch_job(session, api_app, stream_task, tmp_path)
    await vm.step(1, "preview one")
    await vm.ship(job, [{"step_id": 1, "source": "agent", "message": "raw final"}])
    await _finish(session, job, stream_task)

    response = await client.get(
        f"/trials/{make_stream_ref(job.job_id, TRIAL_NAME)}/stream",
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 200
    assert "authoritative trajectory unavailable" in response.text
    assert "raw final" not in response.text and "event: complete" not in response.text


async def test_a_relay_bucket_in_another_estate_is_unavailable_not_missing(
    client, session, api_app, users, stream_task, tmp_path
) -> None:
    from ge_api.services.job_logs import live_relay_store_for

    job, _vm = await _batch_job(session, api_app, stream_task, tmp_path)
    job.external_ref = json.dumps({"bucket": "someone-elses", "project": "other"})
    await session.flush()
    services = api_app.state.services
    api_app.state.live_relay_store = live_relay_store_for(services.settings)

    response = await client.get(
        f"/trials/{make_stream_ref(job.job_id, TRIAL_NAME)}/stream",
        headers=as_user("dev-contributor"),
    )
    job_read = await client.get(
        f"/jobs/{job.job_id}", headers=as_user("dev-contributor")
    )

    assert response.status_code == 503, response.text
    # The job page still loads; it just lists no live trial.
    assert job_read.status_code == 200 and job_read.json()["live_trial_ids"] == []


async def test_a_long_finished_stream_delivers_every_page_before_it_closes(
    client, session, api_app, users, stream_task, tmp_path, monkeypatch
) -> None:
    """Self-review (445): one read is capped at a page of batches; closing after the
    first page dropped every later step. Red before: only step 1 arrived."""
    import ge_core.live_relay as relay

    # A read stops once its byte budget is spent: one batch per read here.
    monkeypatch.setattr(relay, "MAX_READ_BYTES", 1)
    job, vm = await _batch_job(session, api_app, stream_task, tmp_path)
    for step_id in range(1, 9):
        await vm.step(step_id, f"preview {step_id}")
    await vm.ship(job, [{"step_id": 1, "source": "agent", "message": "final"}])
    await _finish(session, job, stream_task)

    response = await client.get(
        f"/trials/{make_stream_ref(job.job_id, TRIAL_NAME)}/stream",
        headers=as_user("dev-contributor"),
    )

    text = response.text
    assert [text.count(f"id: {step_id}\n") for step_id in range(1, 9)] == [1] * 8
    assert text.index("id: 8\n") < text.index("event: complete")


async def test_the_bucket_client_is_closed_even_if_the_stream_never_starts(
    session, api_app, users, stream_task, tmp_path
) -> None:
    """Self-review (445): the generator's `finally` only runs once iteration begins;
    a client that leaves first must not leak one bucket client per request."""
    from ge_api.services.trial_stream import resolve_trial_stream

    job, vm = await _batch_job(session, api_app, stream_task, tmp_path)
    await vm.step(1, "preview one")
    closes = 0

    async def close() -> None:
        nonlocal closes
        closes += 1

    vm.store.close = close  # type: ignore[attr-defined]
    resolved = await resolve_trial_stream(
        session,
        CONTRIBUTOR,
        make_stream_ref(job.job_id, TRIAL_NAME),
        live_relay_store=api_app.state.live_relay_store,
    )
    assert resolved is not None and resolved.relay is not None

    await resolved.aclose()
    await resolved.aclose()

    assert closes == 1


GRADER_TRIAL_NAME = "widget__graded"


async def _two_vm_finish(
    session, job: JobSubmission, vm: _Vm, task: Task, *, linked: bool
) -> UUID:
    """The two-VM lane as production ships it (walk, 2026-09-18: job 35adaf19 pushed
    `…__X9XMQv2` and ingested `…__VKW7gsf`): the agent VM streams under ITS trial's
    name; the ingested row is the grader's regrade trial, in the grader tree."""
    grader_tree = vm.tree.parent / "vm-grader"
    graded = grader_tree / "jobs" / str(job.job_id) / GRADER_TRIAL_NAME
    (graded / "agent").mkdir(parents=True)
    (graded / "agent" / "trajectory.json").write_text(
        json.dumps(
            {
                "schema_version": "ATIF-v1.7",
                "steps": [{"step_id": 1, "source": "agent", "message": "graded final"}],
            }
        )
    )
    (graded.parent / "result.json").write_text("{}")
    await vm.ship(job, [{"step_id": 1, "source": "agent", "message": "agent final"}])
    agent_digest = json.loads(job.external_ref)["agent"]["output_digest"]
    shipped = await vm.bucket.put_dir_layered(grader_tree)
    job.external_ref = json.dumps(
        {
            "bucket": "ge-dev-batch",
            "project": "ge-dev",
            "phase": "grader",
            "agent": {"output_digest": agent_digest},
            "grader": {"output_digest": shipped.digest},
        }
    )
    trial_id = uuid4()
    session.add(Job(job_id=job.job_id, harbor_payload={}, n_total_trials=1))
    session.add(
        Trial(
            trial_id=trial_id,
            job_id=job.job_id,
            trial_name=GRADER_TRIAL_NAME,
            task_name=task.name,
            agent_name="codex",
            submitted_by=job.submitted_by,  # ingest stamps the submitter on the row
            credential_source=CredentialSource.UNKNOWN,
            harbor_payload={"_ge_agent_trial_name": TRIAL_NAME} if linked else {},
        )
    )
    job.status = RunStatus.SUCCEEDED
    await session.flush()
    return trial_id


@pytest.mark.parametrize("by", ["trial id", "live name"])
async def test_a_two_vm_trial_streams_by_its_id_though_the_vm_pushed_another_name(
    client, session, api_app, users, stream_task, tmp_path, by
) -> None:
    """Red before: 404 by id. Ingest records the agent trial's name, so either
    reference finds the pushed steps, and the final document is the graded trial's."""
    job, vm = await _batch_job(session, api_app, stream_task, tmp_path)
    await vm.step(1, "preview one")
    trial_id = await _two_vm_finish(session, job, vm, stream_task, linked=True)
    reference = (
        str(trial_id) if by == "trial id" else make_stream_ref(job.job_id, TRIAL_NAME)
    )

    response = await client.get(
        f"/trials/{reference}/stream", headers=as_user("dev-contributor")
    )

    assert response.status_code == 200, response.text
    assert response.text.count("id: 1\n") == 1 and "preview one" in response.text
    assert "event: complete" in response.text
    assert f'"trial_id":"{trial_id}"' in response.text
    assert "graded final" in response.text


async def test_a_two_vm_trial_ingested_before_the_link_existed_still_completes(
    client, session, api_app, users, stream_task, tmp_path
) -> None:
    """Every batch trial ingested before this change (the six recovered runs among
    them) has no recorded agent trial name: no replayed steps, but never a 404."""
    job, vm = await _batch_job(session, api_app, stream_task, tmp_path)
    await vm.step(1, "preview one")
    trial_id = await _two_vm_finish(session, job, vm, stream_task, linked=False)

    response = await client.get(
        f"/trials/{trial_id}/stream", headers=as_user("dev-contributor")
    )

    assert response.status_code == 200, response.text
    assert "event: complete" in response.text and "graded final" in response.text
    assert f'"trial_id":"{trial_id}"' in response.text


async def test_an_uningested_two_vm_trial_ends_with_the_agent_trees_document(
    client, session, api_app, users, stream_task, tmp_path
) -> None:
    """A failed run never ingested (the six, before recovery) has no graded trial
    row; its live name's document is in the agent tree, not the grader's."""
    job, vm = await _batch_job(session, api_app, stream_task, tmp_path)
    await vm.step(1, "preview one")
    await _two_vm_finish(session, job, vm, stream_task, linked=False)
    for row in (
        await session.scalars(sa.select(Trial).where(Trial.job_id == job.job_id))
    ).all():
        await session.delete(row)
    job.status = RunStatus.FAILED
    await session.flush()

    response = await client.get(
        f"/trials/{make_stream_ref(job.job_id, TRIAL_NAME)}/stream",
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 200, response.text
    assert "event: failed" in response.text and "agent final" in response.text


async def test_a_stream_held_by_an_unreadable_batch_says_so(
    client, session, api_app, users, stream_task, tmp_path, monkeypatch
) -> None:
    """Review finding 4 (445): the viewer of a wedged preview saw a quiet one. Red
    before: no `degraded` event, just steps that stop."""
    from ge_api.routers import trials as trials_router
    from ge_core.live_relay import live_prefix

    monkeypatch.setattr(trials_router, "_RELAY_POLL_SECONDS", 0.01)
    job, vm = await _batch_job(session, api_app, stream_task, tmp_path)
    await vm.step(1, "preview one")
    await vm.step(2, "preview two")
    second = f"{live_prefix(job.job_id, 'agent')}{TRIAL_NAME}/batches/00000002.jsonl"
    await vm.store.write(second, b"not json\n")
    read_database = trials_router.relay_stream_meta
    polls = 0

    async def the_run_ends_on_the_second_poll(*args, **kwargs):
        nonlocal polls
        polls += 1
        if polls == 2:
            await vm.ship(job, [{"step_id": 1, "source": "agent", "message": "final"}])
            await _finish(session, job, stream_task)
        return await read_database(*args, **kwargs)

    monkeypatch.setattr(
        trials_router, "relay_stream_meta", the_run_ends_on_the_second_poll
    )

    response = await client.get(
        f"/trials/{make_stream_ref(job.job_id, TRIAL_NAME)}/stream",
        headers=as_user("dev-contributor"),
    )

    text = response.text
    assert "preview one" in text and "preview two" not in text
    assert "event: degraded" in text and "waiting on 00000002.jsonl" in text
    # The finished document still arrives: a stalled preview never blocks the result.
    assert text.index("event: degraded") < text.index("event: complete")


@pytest.mark.parametrize("by", ["trial id", "live name"])
@pytest.mark.parametrize("viewer", ["dev-contributor", "dev-admin"])
async def test_private_two_vm_trial_alias_preserves_stream_ownership(
    client, session, api_app, users, stream_task, tmp_path, by, viewer, monkeypatch
) -> None:
    """Persisted privacy protects a grader trial reached through its agent alias."""
    from ge_api.services import trial_stream

    job, vm = await _batch_job(session, api_app, stream_task, tmp_path)
    await vm.step(1, "private preview")
    trial_id = await _two_vm_finish(session, job, vm, stream_task, linked=True)
    trial = await session.get(Trial, trial_id)
    trial.owner_only = True
    await session.flush()
    reference = (
        str(trial_id) if by == "trial id" else make_stream_ref(job.job_id, TRIAL_NAME)
    )
    if viewer != job.submitted_by:

        async def no_output(*args, **kwargs):
            """Private alias resolution cannot touch the relay bucket."""
            pytest.fail("opened private relay for another admin")

        monkeypatch.setattr(trial_stream, "_open_relay", no_output)
    response = await client.get(f"/trials/{reference}/stream", headers=as_user(viewer))
    assert response.status_code == (200 if viewer == job.submitted_by else 404), (
        response.text
    )
    if viewer == job.submitted_by:
        assert "private preview" in response.text
        assert "graded final" in response.text
