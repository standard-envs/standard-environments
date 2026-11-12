"""Acceptance seam from HTTP submission through a local Harbor process."""

from __future__ import annotations

import asyncio
import json
import sys
import textwrap
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from uuid import UUID

import pytest
from harbor_fixtures import job_result, trial_result

from ge_api.services.bundles import ingest_bundle
from ge_api.services.worker_wakes import LIVE_CHANNEL, worker_wakes
from ge_api.testing import SuiteSession, as_user, write_bundle
from ge_core.adapters import local_runner as local_runner_module
from ge_core.adapters.factory import build_services
from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.config import RunnerSettings, Settings
from ge_core.harbor import evidence as harbor_evidence
from ge_core.live_trajectory import LiveStreamState, read_meta
from ge_core.models.sandbox_images import CENTRAL_REPOSITORY
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings
from ge_worker.testing import launch_next

CONTRIBUTOR = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
FIXTURE = (
    Path(__file__).parents[3] / "packages" / "ge-core" / "tests" / "data" / "codex_live"
)


class _Sessionmaker:
    def __init__(self, session) -> None:
        self._session = session

    def __call__(self):
        return _NonClosingSession(self._session)


class _NonClosingSession:
    # The stream and the test share one session, so each takes it in turns.
    def __init__(self, session, turn: asyncio.Lock | None = None) -> None:
        self._session = session
        self._turn = turn

    async def __aenter__(self):
        """Take this turn and hand out the suite's session, kept open across close()."""
        if self._turn is not None:
            await self._turn.acquire()
        return SuiteSession(self._session)

    async def __aexit__(self, *_exc) -> None:
        if self._turn is not None:
            self._turn.release()


async def _wait_for(path: Path) -> None:
    deadline = asyncio.get_running_loop().time() + 5
    while not path.exists():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError(f"timed out waiting for {path.name}")
        await asyncio.sleep(0.01)


def _write_harbor_process(
    path: Path,
    *,
    result: dict,
    running: Path,
    release: Path,
) -> None:
    native = FIXTURE / "native.jsonl"
    trajectory = FIXTURE / "trajectory.json"
    path.write_text(
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import json
            import pathlib
            import shutil
            import sys
            import time
            import yaml

            args = sys.argv[1:]
            config_path = pathlib.Path(args[args.index("-c") + 1])
            config = yaml.safe_load(config_path.read_text())
            output = pathlib.Path(config["jobs_dir"]) / config["job_name"]
            trial = output / "widget__live"
            sessions = trial / "agent" / "sessions" / "2026" / "08" / "17"
            sessions.mkdir(parents=True)
            (trial / "config.json").write_text(
                '{{"agent":{{"name":"codex","model_name":"gpt-5.4-mini"}}}}'
            )
            shutil.copyfile({str(native)!r}, sessions / "rollout.jsonl")
            pathlib.Path({str(running)!r}).write_text("ready")
            while not pathlib.Path({str(release)!r}).exists():
                time.sleep(0.01)
            authoritative = json.loads(pathlib.Path({str(trajectory)!r}).read_text())
            authoritative["authoritative_marker"] = "terminal-only"
            authoritative["steps"][-1]["message"] = (
                "Authoritative terminal replacement."
            )
            (trial / "agent" / "trajectory.json").write_text(
                json.dumps(authoritative)
            )
            (output / "result.json").write_text({json.dumps(result)!r})
            """
        )
    )
    path.chmod(0o755)


async def test_http_job_runs_local_harbor_and_publishes_live_then_terminal_atif(
    client,
    api_app,
    session,
    users,
    bundle_storage,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Http job runs local harbor and publishes live then terminal atif."""
    provider_probes: set[str] = set()
    process_only_sessions = {"widget__live__env", "widget__live__verifier__trial"}

    def process_only_provider_state(_ops, session_id: str):
        assert session_id in process_only_sessions
        provider_probes.add(session_id)
        return "absent"

    # This Python Harbor fixture creates no containers; keep real process and GC checks.
    monkeypatch.setattr(
        harbor_evidence._RealOps, "provider_session_state", process_only_provider_state
    )
    ingested = await ingest_bundle(
        session,
        bundle_storage,
        CONTRIBUTOR,
        write_bundle(tmp_path / "bundle"),
    )
    task = ingested.task
    running = tmp_path / "harbor-running"
    release = tmp_path / "release-harbor"
    trial_id = UUID("11111111-2222-4333-8444-555555555555")
    result_trial = trial_result(
        id=str(trial_id),
        trial_name="widget__live",
        task_name=task.qualified_name,
        _lock_task_digest=task.archive_digest,
        config={"trial_name": "widget__live"},
        agent_info={
            "name": "codex",
            "version": "0.147.0",
            "model_info": {"name": "gpt-5.4-mini", "provider": "openai"},
        },
    )
    harbor = tmp_path / "harbor"
    _write_harbor_process(
        harbor,
        result=job_result([result_trial]),
        running=running,
        release=release,
    )
    settings = Settings(
        data_dir=tmp_path / "data",
        runner=RunnerSettings(work_dir=tmp_path / "runner", harbor_bin=str(harbor)),
    )
    runner = LocalHarborRunner(settings.runner_work_dir, harbor_bin=str(harbor))
    # The implicit Docker lane freezes the bundle's base image at submit (PR
    # 345); this Python Harbor fixture has no daemon, so record the staging
    # request instead of pulling from the registry.
    staged: list[dict[str, str]] = []

    def record_staging(images, **_kwargs):  # noqa: ANN001,ANN003
        staged.append(dict(images))
        return []

    monkeypatch.setattr(local_runner_module, "stage_local_images", record_staging)
    services = replace(
        build_services(settings),
        runner=runner,
        storage=bundle_storage,
    )
    api_app.state.services = services
    # 166: the stream generator's background reads open a fresh connection
    # (`stream_sessionmaker`); a second, uncommitted one can never see this
    # test's writes, so it is wired to the fixture session, as in
    # `test_trial_stream.py`'s `client` fixture.
    session_turn = asyncio.Lock()
    api_app.state.sessionmaker = lambda: _NonClosingSession(session, session_turn)
    worker = JobService(
        _Sessionmaker(session),
        services,
        WorkerSettings(poll_interval_seconds=0.01),
    )
    job_id: UUID | None = None
    stream_request: asyncio.Task | None = None
    try:
        submitted = await client.post(
            "/jobs",
            json={"task_id": str(task.task_id), "agents": ["codex"]},
            headers=as_user("dev-contributor"),
        )
        assert submitted.status_code == 202, submitted.text
        job_id = UUID(submitted.json()["job_id"])
        job = await launch_next(worker, session, job_ids=[job_id])
        assert job is not None and job.job_id == job_id
        assert staged == [
            {"python:3.12-slim": f"{CENTRAL_REPOSITORY}/python@sha256:{'5' * 64}"}
        ]
        await _wait_for(running)

        running_outcome = await worker.poll(session, job)
        assert running_outcome.status is RunStatus.RUNNING
        trial_dir = Path(job.output_dir) / "widget__live"
        deadline = asyncio.get_running_loop().time() + 5
        while (meta := read_meta(trial_dir)) is None:
            if asyncio.get_running_loop().time() >= deadline:
                raise AssertionError("live metadata was not published")
            await asyncio.sleep(0.01)
        assert meta.state is LiveStreamState.RUNNING
        assert meta.total_tokens == 2_664_754
        assert meta.estimated_cost_usd is not None and meta.estimated_cost_usd > 0

        running_job = await client.get(
            f"/jobs/{job_id}", headers=as_user("dev-contributor")
        )
        assert running_job.status_code == 200, running_job.text
        assert running_job.json()["live_trial_ids"] == [meta.stream_ref]

        # The stream endpoint deliberately closes its request session after
        # authorization. This proxy keeps the shared transactional fixture
        # usable while the same HTTP connection remains open during polling.
        from ge_api.deps import get_session

        class _NoCloseSession:
            # The route's authorization lookup is a turn too; its close() ends it.
            held = True

            def __getattr__(self, name):
                return getattr(session, name)

            async def close(self) -> None:
                if self.held:
                    self.held = False
                    session_turn.release()

        async def stream_session():
            await session_turn.acquire()
            request_session = _NoCloseSession()
            try:
                yield request_session
            finally:
                await request_session.close()

        api_app.dependency_overrides[get_session] = stream_session
        stream_request = asyncio.create_task(
            client.get(
                f"/trials/{meta.stream_ref}/stream",
                headers={**as_user("dev-contributor"), "Last-Event-ID": "35"},
            )
        )
        await asyncio.sleep(0.1)
        still_running = read_meta(trial_dir)
        assert still_running is not None
        assert still_running.state is LiveStreamState.RUNNING
        assert not stream_request.done()

        release.write_text("finish")
        await _wait_for(runner.job_dir(job_id) / "exit_code")
        async with session_turn:
            terminal = await worker.poll(session, job)
        assert terminal.status is RunStatus.SUCCEEDED
        assert provider_probes == process_only_sessions
        # A committed job notice also wakes the stream in production; this suite's one
        # open transaction sends none, and the folder watch alone can miss the removal.
        worker_wakes.receive(None, 0, LIVE_CHANNEL, f"job:{job_id}")
        # The open stream now closes from the database on the shared session
        # (`_shipped_closing_events`); let it finish before this test uses it.
        streamed = await asyncio.wait_for(stream_request, timeout=5)

        await session.refresh(job)
        assert job.status is RunStatus.SUCCEEDED

        # 457: the docker lane's folder is gone once the ship confirms. Once a
        # trial is ingested, a client resolves it by id, not by stream ref;
        # `resolve_trial_stream` no longer trusts `read_meta` against a
        # materialised copy (its 0600 self-ownership checks never match a
        # bundle-restored file) and answers from the database instead, the
        # same as a batch lane with nothing pushed under this name.
        from ge_api.services.job_logs import lane_output_storage_for
        from ge_api.services.trial_stream import resolve_trial_stream

        assert not trial_dir.exists()
        lane_output_storage = lane_output_storage_for(
            settings,
            default_storage=bundle_storage,
        )
        resolved = await resolve_trial_stream(
            session,
            CONTRIBUTOR,
            str(trial_id),
            storage=bundle_storage,
            lane_output_storage=lane_output_storage,
        )
        assert resolved is not None
        assert resolved.trial_dir is None
        assert resolved.meta.state is LiveStreamState.COMPLETE
        assert resolved.meta.trial_id == trial_id

        assert streamed.status_code == 200, streamed.text
        assert '"state":"running"' in streamed.text
        assert "id: 35\n" not in streamed.text
        assert streamed.text.count("id: 36\n") == 1
        assert streamed.text.count("id: 39\n") == 1
        assert '"message":"Sanitized message 828."' in streamed.text
        # 457: the stream either read the sealed trajectory before the folder
        # went, or closed from the database after (test_trial_stream covers
        # that path deterministically); it never fails.
        assert "live preview unavailable" not in streamed.text
        assert 'event: complete\ndata: {"state":"complete"' in streamed.text
        assert streamed.text.index("event: step") < streamed.text.index(
            "event: complete"
        )
    finally:
        release.write_text("cleanup")
        if stream_request is not None and not stream_request.done():
            stream_request.cancel()
            with suppress(asyncio.CancelledError):
                await stream_request
        if job_id is not None:
            with suppress(Exception):
                handle = runner.read_handle(job_id)
                if handle is not None:
                    await runner.cancel(handle)
