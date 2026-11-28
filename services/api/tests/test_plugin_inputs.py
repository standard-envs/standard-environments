"""A plugin run's recorded inputs: the routes' own bodies for the target, and each
served run file staged scrubbed, read from a gcpbatch trial's shipped tree."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import Any

import pytest
import sqlalchemy as sa

from ge_api.analysis_targets import AnalysisTarget
from ge_api.plugin_inputs import RESPONSES_FILE, RunReads, record_inputs
from ge_api.services.analyses import AnalysisTargetSpec
from ge_api.settings import get_api_settings
from ge_api.testing import as_user
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.layer_manifest import encode_layer_manifest
from ge_core.models.task import TaskVisibility
from ge_core.native_projection_registry import HARNESS_LIVE_PROFILES
from ge_core.plugin_exec import stage_run_files
from ge_core.ports.identity import Principal, Role
from ge_core.run_plugins import RUN_FILES_LIST, plugin

REPO = Path(__file__).resolve().parents[3]
RUN_ANALYSIS = plugin("run-analysis", REPO / "packages" / "plugins")


async def _batch_trial(session, tmp_path: Path, *, submitted_by: str):
    """A finished trial whose run folder exists only as the grader phase's shipped
    tree in a lane bucket, as `gcp_batch` ships it (see writes_nothing's batch test)."""
    from test_trial_artifacts_api import _run, _task, _write_output_archive

    from ge_api.db.tables import JobProviderPhase, JobSubmission

    task = await _task(session, name="widget", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task, submitted_by=submitted_by)
    job = await session.get(JobSubmission, trial.job_id)
    assert job is not None and job.output_dir is not None
    local_output = Path(job.output_dir)
    _write_output_archive(local_output / trial.trial_name)
    lane_bucket = LocalFileStorage(tmp_path / "lane-bucket")
    shipped = await lane_bucket.put_dir_layered(local_output.parent.parent)
    job.environment = "gcpbatch"
    job.output_dir = str(tmp_path / "never-on-this-host" / "grader" / "jobs" / "x")
    session.add(
        JobProviderPhase(
            job_id=job.job_id,
            phase="grader",
            provider="gcpbatch",
            external_job_name="ge-grader",
            output_digest=shipped.digest,
        )
    )
    # The trial reader closes the session before storage reads, as the route does;
    # committed here, the rows stay in the test's outer transaction past that close.
    await session.commit()
    shutil.rmtree(local_output.parent.parent)

    async def lane_outputs(job, phase: str):
        """The job's lane bucket."""
        return lane_bucket

    return trial, job, lane_outputs


def _reads(api_app, lane_outputs) -> RunReads:
    """The test app's stores, with the lane bucket the trial shipped to."""

    async def no_relay(job, phase: str):
        """No live stream: every job here has ingested trials."""
        return None

    services = api_app.state.services
    return RunReads(
        services=services,
        api_settings=get_api_settings(),
        artifact_storage=services.storage,
        original_storage=services.storage,
        lane_outputs=lane_outputs,
        live_relays=no_relay,
    )


def _jobs(*job_ids) -> AnalysisTargetSpec:
    """A jobs target."""
    return AnalysisTargetSpec(kind=AnalysisTarget.JOBS, job_ids=tuple(job_ids))


async def _laid_out(storage, bucket, entries, inputs: Path) -> None:  # noqa: ANN001
    """The inputs folder as the job leaves it: *storage*'s recorded files copied, and
    each listed run file read from *bucket*, the shared CAS in production."""
    inputs.mkdir()
    files = [e for e in entries if e.path.startswith("files/")]
    for entry in entries:
        if entry not in files:
            target = inputs / entry.path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(await storage.get_bytes(entry.digest))
    (inputs / RUN_FILES_LIST).write_bytes(encode_layer_manifest(files))
    await stage_run_files(bucket, inputs)


async def _responses(storage, entries) -> dict:
    """The recorded responses document among *entries*."""
    (entry,) = [e for e in entries if e.path == RESPONSES_FILE]
    return json.loads(await storage.get_bytes(entry.digest))


def _evidence(body: dict[str, Any]) -> dict[str, Any]:
    """A trial body without the viewer's grading retry choices."""
    return {key: value for key, value in body.items() if "grading_" not in key}


async def test_recorded_bodies_are_the_routes_own_and_files_are_served_scrubbed(
    client, session, users, tmp_path: Path, api_app
) -> None:
    """Every recorded body is the route's answer to the launcher, its file listing cut
    to what records as rows, and each staged file equals its scrubbed download."""
    from test_trial_artifacts_api import AGENT, LEAKED, RUNNER

    from ge_api.services.trial_records import recorded as recorded_kinds

    trial, job, lane_outputs = await _batch_trial(
        session, tmp_path, submitted_by=RUNNER
    )
    api_app.state.lane_output_storage = lane_outputs
    storage = api_app.state.services.storage
    principal = Principal(user_id=RUNNER, role=Role.CONTRIBUTOR)
    try:
        entries = await record_inputs(
            session,
            _reads(api_app, lane_outputs),
            principal,
            _jobs(job.job_id),
            RUN_ANALYSIS,
        )
        recorded = await _responses(storage, entries)
        headers = as_user(RUNNER)
        for route, body in recorded.items():
            served = await client.get(route, headers=headers)
            assert served.status_code == 200, route
            if route.endswith("/files"):
                rows = served.json()["files"]
                # No copy has run here, so no record says which ATIF parses.
                paths = [r["path"] for r in rows]
                atifs = [p for p in paths if p.endswith("/agent/trajectory.json")]
                kinds = recorded_kinds(paths, trial.trial_name, AGENT, atifs)
                assert body["files"] == [r for r in rows if r["path"] in kinds]
                assert body["omitted_unrecorded"] == len(rows) - len(body["files"])
            elif route.startswith("/tasks/"):
                # The bundle link is signed per read; everything else is the route's.
                assert {**body, "download_url": None} == {
                    **served.json(),
                    "download_url": None,
                }
            elif route.startswith("/trials/"):
                # A run reads evidence: the retry choices are the page's buttons.
                assert _evidence(body) == _evidence(served.json()), route
                assert body["grading_task_versions"] == []
                assert body["grading_retry_reason"] is None
            else:
                assert body == served.json(), route
        staged = {e.path: e for e in entries if e.path != RESPONSES_FILE}
        prefix = f"files/{trial.trial_id}/"
        # The job's scrub, against the route's: the agent reads what a download serves.
        inputs = tmp_path / "inputs"
        await _laid_out(
            storage, await lane_outputs(job, "grader"), staged.values(), inputs
        )
        for path in staged:
            served = await client.get(
                f"/trials/{trial.trial_id}/files/download",
                params={"path": path.removeprefix(prefix)},
                headers=headers,
            )
            assert (inputs / path).read_bytes() == served.content, path
            assert LEAKED.encode() not in served.content
    finally:
        del api_app.state.lane_output_storage

    listed = {
        row["path"] for row in recorded[f"/trials/{trial.trial_id}/files"]["files"]
    }
    assert set(recorded) == {
        f"/jobs/{job.job_id}",
        f"/trials/{trial.trial_id}",
        f"/tasks/{job.task_id}",
        f"/trials/{trial.trial_id}/files",
    }
    # The trial's workspace archive under `artifacts/` records nothing: never listed.
    assert any(path.endswith("/agent/trajectory.json") for path in listed)
    assert not any("/artifacts/" in path for path in listed)
    assert {prefix + path for path in listed} == set(staged)


async def test_another_users_job_is_neither_recorded_nor_staged(
    session, users, tmp_path: Path, api_app
) -> None:
    """The recorder reads as the launcher: a job they may not read leaves no trace."""
    from test_trial_artifacts_api import RUNNER, STRANGER

    _, job, lane_outputs = await _batch_trial(session, tmp_path, submitted_by=RUNNER)
    stranger = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)

    entries = await record_inputs(
        session,
        _reads(api_app, lane_outputs),
        stranger,
        _jobs(job.job_id),
        RUN_ANALYSIS,
    )

    assert [e.path for e in entries] == [RESPONSES_FILE]
    assert await _responses(api_app.state.services.storage, entries) == {}


async def test_a_tree_is_read_with_the_recording_session_out_of_its_transaction(
    session, users, tmp_path: Path, api_app, monkeypatch
) -> None:
    """CI review (PR 827): a stored tree is opened after `session.close`, so no
    connection sits in a transaction while a round's listings read the bucket."""
    from test_trial_artifacts_api import RUNNER

    _, job, lane_outputs = await _batch_trial(session, tmp_path, submitted_by=RUNNER)
    bucket = await lane_outputs(job, "grader")
    get_prefix = bucket.get_prefix
    open_during_read: list[bool] = []

    async def watched(digest, max_bytes):  # noqa: ANN001, ANN202
        """Read the manifest, noting whether the session is in a transaction."""
        open_during_read.append(session.in_transaction())
        return await get_prefix(digest, max_bytes)

    monkeypatch.setattr(bucket, "get_prefix", watched)

    await record_inputs(
        session,
        _reads(api_app, lane_outputs),
        Principal(user_id=RUNNER, role=Role.CONTRIBUTOR),
        _jobs(job.job_id),
        RUN_ANALYSIS,
    )

    assert open_during_read and not any(open_during_read)


async def test_the_responses_upload_with_the_recording_session_out_of_its_transaction(
    session, users, tmp_path: Path, api_app, monkeypatch
) -> None:
    """Codex review (PR 1426): the current-record lookup ran after the trial reader
    closed the session, so a transaction stayed open through the responses upload."""
    from test_trial_artifacts_api import RUNNER
    from test_trial_records import _stored_trial

    from ge_api.services.trial_records import save_trial_records

    trial, job, lane_outputs = await _stored_trial(session, tmp_path)
    storage = api_app.state.services.storage
    saved = await save_trial_records(
        session,
        trial.trial_id,
        secrets=api_app.state.services.secrets,
        storage=storage,
        lane_output_storage=lane_outputs,
    )
    assert saved is not None and saved["state"] == "available"
    put_bytes = storage.put_bytes
    open_during_upload: list[bool] = []

    async def watched(body, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        """Store the responses, noting whether the session is in a transaction."""
        open_during_upload.append(session.in_transaction())
        return await put_bytes(body, *args, **kwargs)

    monkeypatch.setattr(storage, "put_bytes", watched)

    await record_inputs(
        session,
        _reads(api_app, lane_outputs),
        Principal(user_id=RUNNER, role=Role.CONTRIBUTOR),
        _jobs(job.job_id),
        RUN_ANALYSIS,
    )

    assert open_during_upload and not any(open_during_upload)


async def test_the_plugin_replays_the_recording_into_its_run_index(
    session, users, tmp_path: Path, api_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`ra_fetch --recorded` on the staged inputs indexes the job and links its files,
    with no platform URL or key set."""
    from test_trial_artifacts_api import RUNNER

    trial, job, lane_outputs = await _batch_trial(
        session, tmp_path, submitted_by=RUNNER
    )
    storage = api_app.state.services.storage
    principal = Principal(user_id=RUNNER, role=Role.CONTRIBUTOR)
    entries = await record_inputs(
        session,
        _reads(api_app, lane_outputs),
        principal,
        _jobs(job.job_id),
        RUN_ANALYSIS,
    )
    inputs = tmp_path / "inputs"
    await _laid_out(storage, await lane_outputs(job, "grader"), entries, inputs)
    monkeypatch.syspath_prepend(str(RUN_ANALYSIS.folder / "src" / "scripts"))
    monkeypatch.delenv("RUN_ANALYSIS_API_URL", raising=False)
    sys.modules.pop("ra_fetch", None)
    import ra_fetch

    out = tmp_path / "out"
    code = ra_fetch.main(
        [
            "--job",
            str(job.job_id),
            "--recorded",
            str(inputs),
            "--out",
            str(out),
            "--json",
        ]
    )

    index = json.loads((out / "run.json").read_text())
    (execution,) = index["executions"]
    assert code == 0
    assert execution["trial_id"] == str(trial.trial_id)
    folder = out / execution["files"]["dir"]
    assert (folder / trial.trial_name / "agent" / "trajectory.json").is_file()
    # Its one archive sits under `artifacts/`, which records nothing, so none is listed.
    assert execution["files"]["omitted"] == []
    # A task with no layered bundle answers 409 on its tree: nothing is recorded, and
    # the plugin counts it as its own problem.
    assert f"/tasks/{job.task_id}/tree" not in await _responses(storage, entries)
    assert index["tasks"][str(job.task_id)]["problem"] is None


async def test_the_recording_holds_each_task_tree_and_the_plugin_reads_its_problem(
    session, users, tmp_path: Path, api_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run-analysis counts habits by problem, the files a task gives the agent, so the
    recording holds each task's whole tree for an in-app run (analysis 599006a8)."""
    import hashlib

    from test_trial_artifacts_api import RUNNER

    from ge_api.db.tables import Task

    trial, job, lane_outputs = await _batch_trial(
        session, tmp_path, submitted_by=RUNNER
    )
    storage = api_app.state.services.storage
    bundle = tmp_path / "bundle"
    files = {
        "instruction.md": "Review the change.\n",
        "task.toml": 'version = "1.0"\n',
        "environment/Dockerfile": "FROM scratch\n",
        "tests/test.sh": "exit 0\n",
    }
    for name, text in files.items():
        (bundle / name).parent.mkdir(parents=True, exist_ok=True)
        (bundle / name).write_text(text)
    task = await session.get(Task, job.task_id)
    assert task is not None
    task.archive_digest = (await storage.put_dir_layered(bundle)).digest
    await session.commit()

    entries = await record_inputs(
        session,
        _reads(api_app, lane_outputs),
        Principal(user_id=RUNNER, role=Role.CONTRIBUTOR),
        _jobs(job.job_id),
        RUN_ANALYSIS,
    )

    tree = (await _responses(storage, entries))[f"/tasks/{job.task_id}/tree"]
    recorded = {e["path"]: e["digest"] for e in tree["entries"] if not e["directory"]}
    assert sorted(recorded) == sorted(files) and tree["total"] == len(tree["entries"])
    inputs = tmp_path / "inputs"
    await _laid_out(storage, await lane_outputs(job, "grader"), entries, inputs)
    monkeypatch.syspath_prepend(str(RUN_ANALYSIS.folder / "src" / "scripts"))
    monkeypatch.delenv("RUN_ANALYSIS_API_URL", raising=False)
    sys.modules.pop("ra_fetch", None)
    import ra_fetch

    out = tmp_path / "out"
    argv = ["--job", str(job.job_id), "--recorded", str(inputs), "--out", str(out)]
    assert ra_fetch.main(argv) == 0
    given = "".join(
        f"{name}\t{recorded[name]}\n"
        for name in ("environment/Dockerfile", "instruction.md")
    )
    index = json.loads((out / "run.json").read_text())
    assert index["tasks"][str(job.task_id)]["problem"] == (
        "sha256:" + hashlib.sha256(given.encode()).hexdigest()
    )


async def test_a_cut_listing_is_walked_by_directory_into_every_file(
    session, users, tmp_path: Path, api_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run folder past the one-call listing cap is recorded whole, walked one
    directory at a time from the root, as `ra_fetch.list_files` walks it."""
    from test_trial_artifacts_api import RUNNER

    from ge_api.services import trial_artifacts

    trial, job, lane_outputs = await _batch_trial(
        session, tmp_path, submitted_by=RUNNER
    )
    principal = Principal(user_id=RUNNER, role=Role.CONTRIBUTOR)
    whole = await record_inputs(
        session,
        _reads(api_app, lane_outputs),
        principal,
        _jobs(job.job_id),
        RUN_ANALYSIS,
    )
    monkeypatch.setattr(trial_artifacts, "MAX_RUN_FILES", 2)

    walked = await record_inputs(
        session,
        _reads(api_app, lane_outputs),
        principal,
        _jobs(job.job_id),
        RUN_ANALYSIS,
    )

    storage = api_app.state.services.storage
    route = f"/trials/{trial.trial_id}/files"
    listed = {
        row["path"] for row in (await _responses(storage, walked))[route]["files"]
    }
    first = (await _responses(storage, whole))[route]
    expected = {row["path"] for row in first["files"]}
    assert expected and len(first["files"]) + first["omitted_unrecorded"] > 2
    assert listed == expected
    assert {e.path for e in walked} == {e.path for e in whole}


async def test_a_walked_stored_listing_reads_its_manifest_once(
    session, users, tmp_path: Path, api_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Walking a cut listing reads the stored manifest once, not once per directory:
    each read scrubs every path in the tree, so a walk of D directories cost D reads."""
    from test_trial_artifacts_api import RUNNER

    from ge_api.services import trial_artifacts

    _trial, job, lane_outputs = await _batch_trial(
        session, tmp_path, submitted_by=RUNNER
    )
    monkeypatch.setattr(trial_artifacts, "MAX_RUN_FILES", 2)
    reads: list[object] = []
    manifest_rows = trial_artifacts._manifest_run_rows

    def counted(resolved):
        """`_manifest_run_rows`, counting each read."""
        reads.append(resolved)
        return manifest_rows(resolved)

    monkeypatch.setattr(trial_artifacts, "_manifest_run_rows", counted)

    await record_inputs(
        session,
        _reads(api_app, lane_outputs),
        Principal(user_id=RUNNER, role=Role.CONTRIBUTOR),
        _jobs(job.job_id),
        RUN_ANALYSIS,
    )

    assert len(reads) == 1


def test_a_round_analysis_takes_the_revision_its_inputs_recorded() -> None:
    """The worker records the round as it stands when the job starts; the analysis is
    relabeled to that revision and membership, not the one seen at the click."""
    from uuid import uuid4

    from ge_api.db.tables import Analysis
    from ge_api.plugin_inputs import bind_recorded_round

    round_id = uuid4()
    analysis = Analysis(
        target_kind=AnalysisTarget.ROUND,
        round_id=round_id,
        round_revision=1,
        membership_digest="sha256:" + "a" * 64,
        producer="run-analysis@0.3.0",
    )
    recorded = {
        f"/rounds/{round_id}": {
            "round_id": str(round_id),
            "revision": 2,
            "membership_digest": "sha256:" + "b" * 64,
            "members": [],
        }
    }

    bind_recorded_round(analysis, recorded)

    assert (analysis.round_revision, analysis.membership_digest) == (
        2,
        "sha256:" + "b" * 64,
    )


def test_a_directory_page_still_cut_leaves_the_listing_marked_cut(monkeypatch) -> None:
    """A directory page the stored manifest cut below stays cut after the walk, so the
    recorded listing says so and the plugin's replay names a `listing_cut`."""
    from types import SimpleNamespace

    from ge_api import plugin_inputs

    pages = {
        None: SimpleNamespace(files=[], truncated=True, directories=[]),
        "": SimpleNamespace(files=["a.txt"], truncated=False, directories=["deep"]),
        "deep": SimpleNamespace(files=["deep/b.txt"], truncated=True, directories=[]),
    }
    monkeypatch.setattr(
        plugin_inputs,
        "run_file_pages",
        lambda resolved: pages.__getitem__,
    )

    listing = plugin_inputs._whole_listing(None)  # type: ignore[arg-type]

    assert listing["files"] == ["a.txt", "deep/b.txt"]
    assert listing["truncated"] is True


async def test_a_failed_store_closes_the_run_file_stream(monkeypatch) -> None:
    """When the CAS write fails partway, the download's stream is closed at once rather
    than left open while staging unwinds."""
    from types import SimpleNamespace

    from ge_api import plugin_inputs

    closed: list[bool] = []

    def chunks():  # noqa: ANN202
        """A served file's chunks, noting when the stream is closed."""
        try:
            yield b"first"
            yield b"second"
        finally:
            closed.append(True)

    class _FailingStorage:
        """A store that fails after reading the first chunk."""

        async def put_stream(self, reader, *, size):  # noqa: ANN001, ANN202
            """Read a little, then fail as an upload would."""
            reader.read(5)
            raise OSError("upload failed")

    monkeypatch.setattr(plugin_inputs, "_served_size", lambda resolved, path: 11)
    monkeypatch.setattr(
        plugin_inputs,
        "open_run_file_download",
        lambda resolved, path: SimpleNamespace(chunks=chunks()),
    )

    with pytest.raises(OSError, match="upload failed"):
        await plugin_inputs._stage_file(_FailingStorage(), None, "agent/log.txt")  # type: ignore[arg-type]
    assert closed == [True]


async def test_an_admins_round_is_recorded_with_the_admins_reach(
    session, users
) -> None:
    """Principal (PR 827): an admin may analyze any run, owned or not, so a round they
    launch reads every member; its report then says whether it read a private one."""
    from uuid import uuid4

    from ge_api.db.tables import Analysis
    from ge_api.plugin_inputs import staging_target

    analysis = Analysis(
        analysis_id=uuid4(),
        target_kind=AnalysisTarget.ROUND,
        round_id=uuid4(),
        submitted_by="dev-admin",
        producer="run-analysis@0.3.0",
    )

    target = await staging_target(session, analysis)

    assert (target.principal.user_id, target.principal.is_admin) == ("dev-admin", True)


async def test_inputs_are_public_only_when_every_run_read_is_the_launchers(
    session, users, tmp_path: Path
) -> None:
    """Devin (PR 827): a job's row and files go only to its owner and admins, so an
    admin's report that read another's run, even of a benchmark task, is not public."""
    from test_trial_artifacts_api import RUNNER, STRANGER, _run, _task

    from ge_api.plugin_inputs import public_inputs

    private = await _task(session, name="secret", visibility=TaskVisibility.PRIVATE)
    shown = await _task(session, name="shown", visibility=TaskVisibility.BENCHMARK)
    own = await _run(session, tmp_path / "own", task=private, submitted_by=RUNNER)
    theirs = await _run(session, tmp_path / "b", task=shown, submitted_by=STRANGER)
    read = {f"/jobs/{own.job_id}": {}, f"/trials/{own.trial_id}": {}}

    assert await public_inputs(session, {}, RUNNER) is True
    assert await public_inputs(session, read, RUNNER) is True
    assert (
        await public_inputs(session, {**read, f"/jobs/{theirs.job_id}": {}}, RUNNER)
        is False
    )


async def test_a_failed_file_stops_its_siblings_before_the_run_folder_closes(
    monkeypatch,
) -> None:
    """CI review and gitar (PR 827): when one file fails, reads already running in
    threads finish before the trial's artifact reference closes, never after it."""
    import asyncio
    import threading
    import time
    from types import SimpleNamespace
    from uuid import uuid4

    from ge_api import plugin_inputs

    closed = asyncio.Event()
    late: list[str] = []
    finished: list[str] = []
    all_read = threading.Event()

    class Resolved:
        """A trial's artifacts that note when they are closed."""

        agent_name = "codex"
        trial_dir = PurePosixPath(f"jobs/run/{TRIAL}")
        tree = None

        async def aclose(self) -> None:
            """Close the reference."""
            closed.set()

    async def resolve(*_args, phase=None, **_kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        """The trial's artifacts; only a regraded trial has an agent phase."""
        return Resolved() if phase is None else None

    async def stage_file(storage, resolved, path):  # noqa: ANN001, ANN202
        """One file fails at once; the others are still reading."""
        if path.endswith("/bad.json"):
            raise OSError("read failed")

        def read() -> None:
            """A read in a thread, as the real one is; a cancel does not stop it."""
            time.sleep(0.2)
            if closed.is_set():
                late.append(path)
            finished.append(path)
            if len(finished) == 2:
                all_read.set()

        await asyncio.to_thread(read)
        return None

    listing = {
        "files": [_row(f"{TRIAL}/verifier/{name}.json") for name in ("bad", "a", "b")]
    }
    monkeypatch.setattr(plugin_inputs, "resolve_trial_artifacts", resolve)
    monkeypatch.setattr(plugin_inputs, "_whole_listing", lambda resolved: listing)
    monkeypatch.setattr(plugin_inputs, "_stage_file", stage_file)
    monkeypatch.setattr(plugin_inputs, "record_paths", _holding())
    recorder = SimpleNamespace(
        reads=SimpleNamespace(
            artifact_storage=None,
            original_storage=None,
            lane_outputs=None,
            services=SimpleNamespace(storage=None),
        ),
        session=SimpleNamespace(close=_holding()),
        principal=None,
        responses={},
    )

    with pytest.raises(OSError):
        await plugin_inputs._stage_trial(recorder, uuid4(), ())  # type: ignore[arg-type]
    # Assert once both reads have finished, however slowly the threads ran.
    assert await asyncio.to_thread(all_read.wait, 10)
    assert late == []


async def test_a_cancelled_staging_lets_thread_reads_finish_before_closing(
    monkeypatch,
) -> None:
    """gitar (PR 827): a run cancelled mid-staging does not cancel reads already in
    threads; the trial's artifact reference closes only after they finish."""
    import asyncio
    import contextlib
    import time
    from types import SimpleNamespace
    from uuid import uuid4

    from ge_api import plugin_inputs

    closed = asyncio.Event()
    reading = asyncio.Event()
    late: list[str] = []
    loop = asyncio.get_running_loop()

    class Resolved:
        """A trial's artifacts that note when they are closed."""

        agent_name = "codex"
        trial_dir = PurePosixPath(f"jobs/run/{TRIAL}")
        tree = None

        async def aclose(self) -> None:
            """Close the reference."""
            closed.set()

    async def resolve(*_args, phase=None, **_kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        """The trial's artifacts; only a regraded trial has an agent phase."""
        return Resolved() if phase is None else None

    async def stage_file(storage, resolved, path):  # noqa: ANN001, ANN202
        """A read in a thread, which notes whether the reference closed under it."""

        def read() -> None:
            """Read for a while; a cancel does not stop it."""
            loop.call_soon_threadsafe(reading.set)
            time.sleep(0.2)
            if closed.is_set():
                late.append(path)

        await asyncio.to_thread(read)
        return None

    listing = {"files": [_row(f"{TRIAL}/verifier/{name}.json") for name in ("a", "b")]}
    monkeypatch.setattr(plugin_inputs, "resolve_trial_artifacts", resolve)
    monkeypatch.setattr(plugin_inputs, "_whole_listing", lambda resolved: listing)
    monkeypatch.setattr(plugin_inputs, "_stage_file", stage_file)
    monkeypatch.setattr(plugin_inputs, "record_paths", _holding())
    recorder = SimpleNamespace(
        reads=SimpleNamespace(
            artifact_storage=None,
            original_storage=None,
            lane_outputs=None,
            services=SimpleNamespace(storage=None),
        ),
        session=SimpleNamespace(close=_holding()),
        principal=None,
        responses={},
    )

    staging = asyncio.create_task(
        plugin_inputs._stage_trial(recorder, uuid4(), ())  # type: ignore[arg-type]
    )
    await reading.wait()
    staging.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await staging
    await asyncio.sleep(0.3)

    assert late == []


@pytest.mark.parametrize("budget", [None, 1, 1500])
async def test_comparison_stages_exact_source_reports_and_rechecks_access(
    session, users, api_app, monkeypatch, budget
) -> None:
    """Synthesis reads immutable reports under the launcher's permissions."""
    from uuid import uuid4

    from test_analyses_api import OWNER, STRANGER, _custom_run_group

    from ge_api.db.tables import Analysis
    from ge_api.plugin_inputs import comparison_inputs
    from ge_api.services.analyses import AnalysisTargetMissing
    from ge_core.layer_manifest import LayerEntry, encode_layer_manifest

    group_id = (await _custom_run_group(session, OWNER)).group_id
    storage = api_app.state.services.storage
    entries = []
    for name, content in {
        "SUMMARY.md": '"' * 300 if budget == 1500 else "# Master report\n",
        "metrics.json": '{"schema":1,"extractor_version":1,"executions":[]}',
        "recommendations.json": '{"schema":1,"suggestions":[],"verdicts":[]}',
    }.items():
        raw = content.encode()
        stored = await storage.put_bytes(raw)
        entries.append(LayerEntry(name, stored.digest, len(raw)))
    manifest = await storage.put_bytes(encode_layer_manifest(entries))
    ids = [uuid4(), uuid4()]
    session.add_all(
        Analysis(
            analysis_id=identifier,
            target_kind="run_group",
            group_id=group_id,
            submitted_by=OWNER,
            producer="run-analysis@0.4.0",
            agent="codex",
            status="ready",
            manifest_digest=manifest.digest,
            file_count=3,
            unpacked_bytes=sum(entry.size for entry in entries),
        )
        for identifier in ids
    )
    await session.flush()
    spec = AnalysisTargetSpec(
        kind=AnalysisTarget.COMPARISON,
        analysis_ids=tuple(ids),
        baseline_analysis_id=ids[0],
    )
    reads = _reads(api_app, None)
    if budget is not None:
        from unittest.mock import AsyncMock

        from ge_api import plugin_inputs

        monkeypatch.setattr(
            plugin_inputs, "MAX_COMPARISON_INPUT_BYTES", budget, raising=False
        )
        read = AsyncMock(wraps=plugin_inputs.read_analysis_file)
        monkeypatch.setattr(plugin_inputs, "read_analysis_file", read)
        with pytest.raises(ValueError, match="comparison inputs exceed"):
            await comparison_inputs(
                session, reads, Principal(user_id=OWNER, role=Role.CONTRIBUTOR), spec
            )
        if budget == 1:
            read.assert_not_awaited()
        else:
            assert 2 * sum(entry.size for entry in entries) < budget
            assert read.await_count > 0
        return
    staged = await comparison_inputs(
        session, reads, Principal(user_id=OWNER, role=Role.CONTRIBUTOR), spec
    )
    assert len(staged) == 1 and staged[0].path == "comparison.json"
    snapshot = json.loads(await storage.get_bytes(staged[0].digest))
    assert snapshot["baseline_analysis_id"] == str(ids[0])
    assert {s["manifest_digest"] for s in snapshot["sources"]} == {manifest.digest}
    assert snapshot["sources"][0]["files"]["SUMMARY.md"] == "# Master report\n"
    with pytest.raises(AnalysisTargetMissing):
        await comparison_inputs(
            session, reads, Principal(user_id=STRANGER, role=Role.CONTRIBUTOR), spec
        )


async def test_comparison_staging_slots_bound_parallel_materialization(
    api_app, monkeypatch
) -> None:
    """Concurrent launches share two staging slots and cancellation releases them."""
    import asyncio

    from ge_api import plugin_inputs

    reads = _reads(api_app, None)
    started = 0
    entered = asyncio.Queue()
    release = asyncio.Event()

    async def materialize(*args):
        """Hold a source snapshot in memory until released."""
        nonlocal started
        started += 1
        entered.put_nowait(started)
        await release.wait()
        return []

    monkeypatch.setattr(plugin_inputs, "_comparison_inputs", materialize)
    tasks = [
        asyncio.create_task(plugin_inputs.comparison_inputs(None, reads, None, None))
        for _ in range(4)
    ]
    try:
        async with asyncio.timeout(5):
            assert await entered.get() == 1
            assert await entered.get() == 2
        assert started == 2
        tasks[0].cancel()
        await asyncio.gather(tasks[0], return_exceptions=True)
        async with asyncio.timeout(5):
            assert await entered.get() == 3
        assert started == 3
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.parametrize("private_previous", [False, True])
@pytest.mark.parametrize("target_kind", ["run_group", "jobs", "round", "comparison"])
async def test_previous_recommendations_reach_published_skill_input(
    session, users, api_app, tmp_path, monkeypatch, target_kind, private_previous
) -> None:
    """The staged skill contains prior suggestions and their exact report identity."""
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from sqlalchemy.ext.asyncio import async_sessionmaker
    from test_analyses_api import OWNER, _custom_run_group

    from ge_api import plugin_inputs
    from ge_api.db.tables import Analysis
    from ge_core.bundle import materialise_bundle, skill_reference_parts
    from ge_core.layer_manifest import LayerEntry, encode_layer_manifest

    storage = api_app.state.services.storage
    recommendations = {
        "schema": 1,
        "suggestions": [
            {
                "id": "s1",
                "change": "Check the invariant first",
                "expect": "Catch the missing guard",
            }
        ],
        "verdicts": [],
        "source_analysis_id": "untrusted previous value",
    }
    raw = json.dumps(recommendations).encode()
    blob = await storage.put_bytes(raw)
    manifest = await storage.put_bytes(
        encode_layer_manifest(
            [LayerEntry("recommendations.json", blob.digest, len(raw))]
        )
    )
    prior = Analysis(
        owner_only=private_previous,
        analysis_id=uuid4(),
        target_kind="run_group",
        group_id=(await _custom_run_group(session, OWNER)).group_id,
        producer="run-analysis@0.4.0",
        submitted_by=OWNER,
        status="ready",
        manifest_digest=manifest.digest,
        file_count=1,
        unpacked_bytes=len(raw),
    )
    session.add(prior)
    await session.flush()
    principal = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    target = plugin_inputs.StagingTarget(
        AnalysisTargetSpec(
            kind=AnalysisTarget(target_kind),
            group_id=uuid4() if target_kind == "run_group" else None,
        ),
        principal,
        prior.analysis_id,
    )
    monkeypatch.setattr(plugin_inputs, "record_inputs", AsyncMock(return_value=[]))
    sessions = async_sessionmaker(
        bind=await session.connection(),
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    if target_kind != "run_group":
        with pytest.raises(ValueError, match="distinct run groups"):
            await plugin_inputs.stage_plugin_run(
                target, RUN_ANALYSIS, sessionmaker=sessions, reads=_reads(api_app, None)
            )
        return
    reference, _ = await plugin_inputs.stage_plugin_run(
        target, RUN_ANALYSIS, sessionmaker=sessions, reads=_reads(api_app, None)
    )
    if private_previous:
        from dataclasses import replace

        foreign = replace(
            target, principal=Principal(user_id="dev-admin", role=Role.ADMIN)
        )
        with pytest.raises(ValueError, match="previous analysis is no longer readable"):
            await plugin_inputs.stage_plugin_run(
                foreign,
                RUN_ANALYSIS,
                sessionmaker=sessions,
                reads=_reads(api_app, None),
            )
    parts = skill_reference_parts(reference)
    assert parts is not None
    folder = await materialise_bundle(storage, parts[0], tmp_path / "staged")
    staged = (
        folder / parts[1] / RUN_ANALYSIS.inputs.folder / "previous-recommendations.json"
    )
    assert json.loads(staged.read_text()) == {
        **recommendations,
        "source_analysis_id": str(prior.analysis_id),
    }


def test_comparison_encoding_budget_includes_escaping_and_metadata():
    """Admission and staging share the exact serialized-byte boundary."""
    from ge_api.comparison_limits import encode_comparison_snapshot

    sources = [
        {
            "analysis_id": "source",
            "manifest_digest": "sha256:abc",
            "round_revision": 1,
            "membership_digest": "sha256:def",
            "files": {"SUMMARY.md": '"\n\t漢' * 20},
        }
    ]
    body = encode_comparison_snapshot("baseline", sources)
    assert json.loads(body)["sources"] == sources
    assert len(body) > len(sources[0]["files"]["SUMMARY.md"].encode())
    assert encode_comparison_snapshot("baseline", sources, max_bytes=len(body)) == body
    with pytest.raises(ValueError, match="comparison inputs exceed"):
        encode_comparison_snapshot("baseline", sources, max_bytes=len(body) - 1)


async def test_a_row_scoped_jobs_target_names_only_its_own_trials(
    session, users, tmp_path: Path, api_app
) -> None:
    """A target narrowed to one model's trials records only their routes and trees, the
    job unredacted; the job's root files it stages still carry every model's trials."""
    from uuid import uuid4

    from test_trial_artifacts_api import RUNNER

    from ge_api.db.tables import Trial

    trial, job, lane_outputs = await _batch_trial(
        session, tmp_path, submitted_by=RUNNER
    )
    other = Trial(
        trial_id=uuid4(),
        job_id=job.job_id,
        trial_name="widget__def5678",
        trial_uri=f"file://{tmp_path}/never-written/widget__def5678",
        task_id=trial.task_id,
        task_name=trial.task_name,
        task_digest=trial.task_digest,
        agent_name="codex",
        model_name="gpt-6-luna",
        model_provider="openai",
        submitted_by=RUNNER,
        credential_source=trial.credential_source,
        harbor_payload={},
    )
    session.add(other)
    await session.commit()
    api_app.state.lane_output_storage = lane_outputs
    storage = api_app.state.services.storage
    try:
        entries = await record_inputs(
            session,
            _reads(api_app, lane_outputs),
            Principal(user_id=RUNNER, role=Role.CONTRIBUTOR),
            AnalysisTargetSpec(
                kind=AnalysisTarget.JOBS,
                job_ids=(job.job_id,),
                trial_ids=(trial.trial_id,),
            ),
            RUN_ANALYSIS,
        )
        recorded = await _responses(storage, entries)
    finally:
        del api_app.state.lane_output_storage

    recorded_job = recorded[f"/jobs/{job.job_id}"]
    assert recorded_job["trial_ids"] == [str(trial.trial_id)]
    assert recorded_job["environment"] == "gcpbatch"
    assert f"/trials/{other.trial_id}" not in recorded
    assert not any(str(other.trial_id) in e.path for e in entries)
    assert any(e.path.startswith(f"files/{trial.trial_id}/") for e in entries)


#: A real codex trial of run group 7036925a, as `/trials/{id}/files` lists it
#: (production, 2026-11-02): the job folder's own files sit beside the trial's.
TRIAL = "sha256-c0e53c3abf6b612c7f5fd78c6__x4yQUMR"
#: That trial's files that record as rows (`trial_records.RECORDED_PATHS`).
EVIDENCE = {
    "result.json",
    "job.log",
    "harbor.log",
    f"{TRIAL}/result.json",
    f"{TRIAL}/trial.log",
    f"{TRIAL}/image-build-tests.jsonl",
    f"{TRIAL}/agent/trajectory.json",
    f"{TRIAL}/verifier/result.json",
    f"{TRIAL}/verifier/results.xml",
    f"{TRIAL}/verifier/reward.txt",
    f"{TRIAL}/verifier/test-stdout.txt",
}
#: Its files that stay in storage alone: configs, the native log, the workspace.
UNRECORDED = {
    "config.json",
    "lock.json",
    f"{TRIAL}/config.json",
    f"{TRIAL}/lock.json",
    f"{TRIAL}/agent/codex.txt",
    f"{TRIAL}/agent/sessions/2026/11/02/rollout-2026-11-02T01-51-25-01a199f4.jsonl",
    f"{TRIAL}/artifacts/manifest.json",
    f"{TRIAL}/artifacts/workspace/funcy/calc.py",
}


def _row(path: str) -> dict[str, Any]:
    """A listing row as `_whole_listing` serves it, once encoded."""
    return {
        "path": path,
        "media_type": "text/plain",
        "size_bytes": 1,
        "previewable": True,
        "downloadable": True,
    }


def _holding(paths=frozenset()):  # noqa: ANN001, ANN202
    """`record_paths` for a trial whose current record holds *paths*, or has none."""

    async def record_paths(*_args):  # noqa: ANN002, ANN202
        """The paths the trial's current record holds, or None without one."""
        return None if paths is None else set(paths)

    return record_paths


async def _staged(  # noqa: ANN202
    monkeypatch,  # noqa: ANN001
    agent,  # noqa: ANN001
    paths,  # noqa: ANN001
    held=frozenset(),  # noqa: ANN001
):
    """Stage one trial whose run folder holds *paths*, as *agent* ran it, and whose
    current record holds *held*; the staged paths and the listing the replay reads."""
    from types import SimpleNamespace
    from uuid import uuid4

    from ge_api import plugin_inputs
    from ge_core.layer_manifest import LayerEntry

    class Resolved:
        """A trial's artifacts, naming the harness that ran it."""

        agent_name = agent
        trial_dir = PurePosixPath(f"jobs/run/{TRIAL}")
        tree = None

        async def aclose(self) -> None:
            """Close the reference."""

    async def resolve(*_args, phase=None, **_kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        """The trial's artifacts; only a regraded trial has an agent phase."""
        return Resolved() if phase is None else None

    async def stage_file(_storage, _resolved, path):  # noqa: ANN001, ANN202
        """Every listed file stores."""
        return LayerEntry(path, "sha256:" + "0" * 64, 1)

    listing = {
        "files": [_row(path) for path in paths],
        "truncated": False,
        "directories": [],
    }
    monkeypatch.setattr(plugin_inputs, "resolve_trial_artifacts", resolve)
    monkeypatch.setattr(plugin_inputs, "_whole_listing", lambda resolved: listing)
    monkeypatch.setattr(plugin_inputs, "_stage_file", stage_file)
    monkeypatch.setattr(plugin_inputs, "record_paths", _holding(held))
    recorder = SimpleNamespace(
        reads=SimpleNamespace(
            artifact_storage=None,
            original_storage=None,
            lane_outputs=None,
            services=SimpleNamespace(storage=None),
        ),
        session=SimpleNamespace(close=_holding()),
        principal=None,
        responses={},
    )
    trial_id = uuid4()
    entries = await plugin_inputs._stage_trial(recorder, trial_id, ())
    staged = {entry.path.removeprefix(f"files/{trial_id}/") for entry in entries}
    return staged, recorder.responses[f"/trials/{trial_id}/files"]


async def test_a_job_is_given_the_recorded_evidence_alone(monkeypatch) -> None:
    """The workspace, the native log an ATIF replaced and the configs stay in storage;
    the replay's listing names only what was staged, so it asks for nothing else."""
    staged, recorded = await _staged(monkeypatch, "codex", [*EVIDENCE, *UNRECORDED])

    assert staged == EVIDENCE
    assert {row["path"] for row in recorded["files"]} == EVIDENCE
    assert recorded["omitted_unrecorded"] == len(UNRECORDED)


async def test_a_failed_runs_agent_folder_stages_its_logs_alone(monkeypatch) -> None:
    """A real opencode trial with no ATIF (production, 2026-11-02): its CLI log and the
    log the CLI kept stage, not the rest of the 5,324-file data folder beside them."""
    agent = f"{TRIAL}/agent"
    data = f"{agent}/opencode/xdg-data"
    left = {
        f"{data}/fastmcp/version_cache.json",
        f"{data}/opencode/log/opencode.log",
        f"{data}/opencode/opencode.db",
        f"{data}/opencode/opencode.db-wal",
        f"{data}/opencode/snapshot/global/42099b4af021e53fd8fd4e056c2568d7c2e3ffa8/HEAD",
    }

    staged, _ = await _staged(
        monkeypatch,
        "opencode",
        [*left, f"{agent}/opencode.txt", f"{TRIAL}/result.json"],
    )

    assert staged == {
        f"{agent}/opencode.txt",
        f"{data}/opencode/log/opencode.log",
        f"{TRIAL}/result.json",
    }


async def test_a_failed_runs_streams_and_stderr_stage(monkeypatch) -> None:
    """Failed antigravity trials (production, 2026-11-03) leave an event stream, a
    native trajectory stream and stderr, which say why; the database stays put."""
    agent = f"{TRIAL}/agent"
    logs = {
        f"{agent}/antigravity-stream.jsonl",
        f"{agent}/antigravity-cli.trajectory.jsonl",
        f"{agent}/antigravity-cli.err",
    }

    staged, _ = await _staged(
        monkeypatch,
        "antigravity-cli",
        [*logs, f"{agent}/antigravity-conversation.db"],
    )

    assert staged == logs


async def test_each_step_is_paired_with_its_own_atif(monkeypatch) -> None:
    """A step whose conversion failed keeps its log; its neighbour drops its own."""
    converted = f"{TRIAL}/steps/first/agent"
    failed = f"{TRIAL}/steps/second/agent"
    paths = {
        f"{converted}/claude-code.txt",
        f"{converted}/trajectory.json",
        f"{failed}/claude-code.txt",
    }

    staged, _ = await _staged(monkeypatch, "claude-code", paths)

    assert staged == paths - {f"{converted}/claude-code.txt"}


@pytest.mark.parametrize("name", [*sorted(HARNESS_LIVE_PROFILES), "not-a-harness"])
async def test_beside_an_atif_no_harness_file_stages(monkeypatch, name: str) -> None:
    """Pairing needs no registry row: a native record, the CLI's stderr and a harness
    nobody registered all record nothing beside the ATIF."""
    agent = f"{TRIAL}/agent"
    profile = HARNESS_LIVE_PROFILES.get(name)
    natives = {
        f"{agent}/{native}inner.json" if native.endswith("/") else f"{agent}/{native}"
        for native in (profile.native_files if profile else ("new-cli.txt",))
    }
    beside = {*natives, f"{agent}/{name}.err"}

    staged, _ = await _staged(monkeypatch, name, [*beside, f"{agent}/trajectory.json"])

    assert staged == {f"{agent}/trajectory.json"}


async def test_a_file_the_current_record_holds_stages_beside_an_atif(
    monkeypatch,
) -> None:
    """Grok trial 5a92b9d1, validator step (2026-11-02): its ATIF will not parse, so its
    record holds the CLI log instead, and the job stages what the record holds."""
    step = f"{TRIAL}/steps/validator/agent"
    log = f"{step}/grok-build.txt"
    paths = {f"{step}/trajectory.json", log, f"{step}/grok-build-cli.log"}

    staged, _ = await _staged(monkeypatch, "grok-build", paths, {log})

    assert staged == {f"{step}/trajectory.json", log}


async def test_a_trial_with_no_current_record_stages_each_cli_log(monkeypatch) -> None:
    """Before a copy (a job just finished, or a version's re-copy not yet there) no
    record says which ATIF parses, so grok trial 5a92b9d1's CLI log stages anyway."""
    step = f"{TRIAL}/steps/validator/agent"
    log = f"{step}/grok-build.txt"
    paths = {f"{step}/trajectory.json", log, f"{step}/grok-build-cli.log"}

    staged, _ = await _staged(monkeypatch, "grok-build", paths, None)

    assert staged == {f"{step}/trajectory.json", log}


async def test_with_no_record_a_folder_beside_its_atif_keeps_its_streams_back(
    monkeypatch,
) -> None:
    """Every trial waits for a re-copy after a version bump, so the no-record fallback
    keeps a CLI log alone: a codex run's native rollout stream stays in storage."""
    agent = f"{TRIAL}/agent"
    rollout = f"{agent}/sessions/2026/11/02/rollout-2026-11-02T21-14-03-019a4.jsonl"
    paths = {f"{agent}/trajectory.json", f"{agent}/codex.txt", rollout}

    staged, _ = await _staged(monkeypatch, "codex", paths, None)

    assert staged == {f"{agent}/trajectory.json", f"{agent}/codex.txt"}


async def test_a_state_snapshot_stays_in_storage(monkeypatch) -> None:
    """A step's container state, the agent's output beside its packages, records
    nothing, so none of it stages."""
    state = f"{TRIAL}/steps/review/state"
    snapshot = {
        f"{state}/manifest.json",
        f"{state}/files/workspace/review/findings.json",
        f"{state}/files/usr/local/lib/python3.13/copyreg.pyc",
    }
    trajectory = f"{TRIAL}/steps/review/agent/trajectory.json"

    staged, _ = await _staged(monkeypatch, "codex", [*snapshot, trajectory])

    assert staged == {trajectory}


async def test_a_stage_publishes_the_list_and_no_raw_run_file(
    session, users, tmp_path: Path, api_app, monkeypatch
) -> None:
    """The overlay an agent's job reads names run files only through the list."""
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from sqlalchemy.ext.asyncio import async_sessionmaker
    from test_analyses_api import OWNER, _custom_run_group
    from test_trial_artifacts_api import LEAKED

    from ge_api import plugin_inputs
    from ge_core.bundle import materialise_bundle, skill_reference_parts
    from ge_core.layer_manifest import LayerEntry, decode_layer_manifest

    storage = api_app.state.services.storage
    raw = await storage.put_bytes(f"key {LEAKED}\n".encode())
    path = f"files/{uuid4()}/{TRIAL}/agent/notes.txt"
    monkeypatch.setattr(
        plugin_inputs,
        "record_inputs",
        AsyncMock(return_value=[LayerEntry(path, raw.digest, raw.size_bytes)]),
    )
    target = plugin_inputs.StagingTarget(
        AnalysisTargetSpec(
            kind=AnalysisTarget.RUN_GROUP,
            group_id=(await _custom_run_group(session, OWNER)).group_id,
        ),
        Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
    )
    sessions = async_sessionmaker(
        bind=await session.connection(),
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )

    reference, _ = await plugin_inputs.stage_plugin_run(
        target, RUN_ANALYSIS, sessionmaker=sessions, reads=_reads(api_app, None)
    )

    parts = skill_reference_parts(reference)
    assert parts is not None
    folder = await materialise_bundle(storage, parts[0], tmp_path / "staged")
    inputs = folder / parts[1] / RUN_ANALYSIS.inputs.folder
    listed = decode_layer_manifest((inputs / RUN_FILES_LIST).read_bytes())
    assert [entry.path for entry in listed] == [path]
    assert not (inputs / "files").exists()


async def test_a_stored_trial_is_listed_without_opening_a_file(
    session, users, tmp_path: Path, api_app
) -> None:
    """The worker names each stored object and reads none: the bytes wait for the
    job, so a large selection cannot hold the worker's one GIL (issue 1320)."""
    from test_trial_artifacts_api import RUNNER

    from ge_api.db.tables import JobProviderPhase
    from ge_core.layer_manifest import decode_layer_manifest

    trial, job, lane_outputs = await _batch_trial(
        session, tmp_path, submitted_by=RUNNER
    )
    bucket = await lane_outputs(job, "grader")
    tree = await session.scalar(
        sa.select(JobProviderPhase.output_digest).where(
            JobProviderPhase.job_id == job.job_id
        )
    )
    shipped = decode_layer_manifest(await bucket.get_bytes(tree))
    by_end = {entry.path.rsplit("/", 1)[-1]: entry for entry in shipped if entry.digest}
    opened: list[str] = []
    open_reader = bucket.open_reader

    def counted(digest, **kwargs):  # noqa: ANN001, ANN003, ANN202
        """Note a file body being read."""
        opened.append(digest)
        return open_reader(digest, **kwargs)

    bucket.open_reader = counted
    reads = _reads(api_app, lane_outputs)

    entries = await record_inputs(
        session,
        reads,
        Principal(user_id=RUNNER, role=Role.CONTRIBUTOR),
        _jobs(job.job_id),
        RUN_ANALYSIS,
    )

    files = [e for e in entries if e.path.startswith(f"files/{trial.trial_id}/")]
    assert files
    assert opened == []
    for entry in files:
        stored = by_end[entry.path.rsplit("/", 1)[-1]]
        assert (entry.digest, entry.size) == (stored.digest, stored.size)


async def test_run_files_leave_the_overlay_for_one_list() -> None:
    """The agent's overlay carries a list, so a run file's raw bytes are never
    materialised into HOME; reports and recorded responses stay where they were."""
    from ge_api.plugin_inputs import listed_run_files
    from ge_core.layer_manifest import LayerEntry, decode_layer_manifest
    from ge_core.run_plugins import RUN_FILES_LIST

    class Store:
        """A CAS that keeps what is written to it."""

        def __init__(self) -> None:
            """Nothing stored yet."""
            self.body = b""

        async def put_bytes(self, body, **_):  # noqa: ANN001, ANN003, ANN202
            """Store *body*."""
            self.body = body
            return SimpleNamespace(digest="sha256:" + "1" * 64)

    run_file = LayerEntry("files/t1/trial/agent/log.txt", "sha256:" + "2" * 64, 5)
    report = LayerEntry("reports/a1/SUMMARY.md", "sha256:" + "3" * 64, 7)
    store = Store()

    entries = await listed_run_files(store, [run_file, report])

    assert report in entries
    assert run_file not in entries
    (listed,) = [e for e in entries if e.path == RUN_FILES_LIST]
    assert listed.digest == "sha256:" + "1" * 64
    assert [e.path for e in decode_layer_manifest(store.body)] == [run_file.path]


async def test_inputs_without_run_files_need_no_list() -> None:
    """A comparison staged reports alone, so the job has nothing to read."""
    from ge_api.plugin_inputs import listed_run_files
    from ge_core.layer_manifest import LayerEntry

    report = LayerEntry("reports/a1/SUMMARY.md", "sha256:" + "3" * 64, 7)

    assert await listed_run_files(None, [report]) == [report]  # type: ignore[arg-type]


async def test_recording_a_trial_works_out_no_grading_retry_choices(
    api_app, client, session, users, tmp_path, monkeypatch
) -> None:
    """Those choices read every task version's bundle per trial, for a button no run
    has; recording 250 trials spent half its detail time there, and the page still
    gets them."""
    from test_trial_artifacts_api import RUNNER

    from ge_api.services import trial_projection

    trial, job, lane_outputs = await _batch_trial(
        session, tmp_path, submitted_by=RUNNER
    )
    api_app.state.lane_output_storage = lane_outputs
    worked_out: list[object] = []
    real = trial_projection.regrade_root_trial

    async def counted(db: Any, row: Any, *, check_source: bool = False) -> Any:
        worked_out.append((row.trial_id, check_source))
        return await real(db, row, check_source=check_source)

    monkeypatch.setattr(trial_projection, "regrade_root_trial", counted)
    try:
        await record_inputs(
            session,
            _reads(api_app, lane_outputs),
            Principal(user_id=RUNNER, role=Role.CONTRIBUTOR),
            _jobs(job.job_id),
            RUN_ANALYSIS,
        )
        assert worked_out == []
        served = await client.get(f"/trials/{trial.trial_id}", headers=as_user(RUNNER))
    finally:
        del api_app.state.lane_output_storage

    assert served.status_code == 200
    assert worked_out == [(trial.trial_id, False), (trial.trial_id, True)]


async def test_a_regraded_trials_agent_phase_build_log_is_recorded_staged_and_replayed(
    session, users, tmp_path: Path, api_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2281: staging a regraded trial records `/trials/{id}/files?phase=agent`,
    stages the agent-tree build log without reading it, and replays it in `ra_fetch`."""
    from test_agent_phase_run_folder import (
        BUILD_LOG,
        GRADED,
        GRADER_LOG,
        SOURCE,
        _regraded_trial,
    )
    from test_trial_artifacts_api import RUNNER

    regraded = await _regraded_trial(
        session, tmp_path / "regraded", api_app, grader_log=True
    )
    regraded_outputs = api_app.state.lane_output_storage
    plain = await _regraded_trial(
        session, tmp_path / "plain", api_app, source=False, name="plain"
    )
    plain_outputs = api_app.state.lane_output_storage
    await session.commit()
    del api_app.state.lane_output_storage

    bucket = await regraded_outputs(None, "agent")
    opened: list[str] = []
    open_reader = bucket.open_reader

    def counted(digest, **kwargs):  # noqa: ANN001, ANN003, ANN202
        """Note any stored file body opened during worker staging."""
        opened.append(digest)
        return open_reader(digest, **kwargs)

    bucket.open_reader = counted
    storage = api_app.state.services.storage
    principal = Principal(user_id=RUNNER, role=Role.CONTRIBUTOR)

    entries = await record_inputs(
        session,
        _reads(api_app, regraded_outputs),
        principal,
        _jobs(regraded.job_id),
        RUN_ANALYSIS,
    )
    plain_entries = await record_inputs(
        session,
        _reads(api_app, plain_outputs),
        principal,
        _jobs(plain.job_id),
        RUN_ANALYSIS,
    )

    assert opened == []
    recorded = await _responses(storage, entries)
    agent_route = f"/trials/{regraded.trial_id}/files?phase=agent"
    assert agent_route in recorded
    assert [row["path"] for row in recorded[agent_route]["files"]] == [
        f"{SOURCE}/image-build-environment.jsonl"
    ]
    assert recorded[agent_route]["omitted_unrecorded"] == 2
    plain_recorded = await _responses(storage, plain_entries)
    assert f"/trials/{plain.trial_id}/files?phase=agent" not in plain_recorded

    bucket.open_reader = open_reader
    inputs = tmp_path / "inputs"
    await _laid_out(storage, bucket, entries, inputs)
    monkeypatch.syspath_prepend(str(RUN_ANALYSIS.folder / "src" / "scripts"))
    monkeypatch.delenv("RUN_ANALYSIS_API_URL", raising=False)
    sys.modules.pop("ra_fetch", None)
    import ra_fetch

    out = tmp_path / "out"
    code = ra_fetch.main(
        [
            "--job",
            str(regraded.job_id),
            "--recorded",
            str(inputs),
            "--out",
            str(out),
            "--json",
        ]
    )

    assert code == 0
    index = json.loads((out / "run.json").read_text())
    (execution,) = index["executions"]
    folder = out / execution["files"]["dir"]
    assert (folder / SOURCE / "image-build-environment.jsonl").read_bytes() == BUILD_LOG
    assert (folder / GRADED / "image-build-tests.jsonl").read_bytes() == GRADER_LOG
    assert not (folder / SOURCE / "exception.txt").exists()
    assert "unrecorded" not in execution["files"]


async def test_a_public_regraded_trials_agent_phase_log_stages_for_owners_only(
    session, users, tmp_path: Path, api_app
) -> None:
    """#2281: a public benchmark regraded trial's agent-phase folder uses the run
    folder's owner/admin check (`owned_run_folder_trial`); a non-owner skips it."""
    from test_agent_phase_run_folder import BUILD_LOG, SOURCE, _regraded_trial
    from test_trial_artifacts_api import ADMIN, RUNNER, STRANGER

    from ge_api.db.tables import Task
    from ge_api.plugin_inputs import _Recorder, _stage_trial

    regraded = await _regraded_trial(
        session, tmp_path / "public-regraded", api_app, grader_log=True
    )
    regraded_outputs = api_app.state.lane_output_storage
    task = await session.get(Task, regraded.task_id)
    assert task is not None
    task.provenance = "benchmark_reference"
    task.visibility = TaskVisibility.BENCHMARK
    await session.commit()
    del api_app.state.lane_output_storage

    reads = _reads(api_app, regraded_outputs)
    agent_route = f"/trials/{regraded.trial_id}/files?phase=agent"
    agent_path = f"files/{regraded.trial_id}/{SOURCE}/image-build-environment.jsonl"

    stranger_recorder = _Recorder(
        session, reads, Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    )
    stranger_entries = await _stage_trial(stranger_recorder, regraded.trial_id, ())
    assert f"/trials/{regraded.trial_id}/files" in stranger_recorder.responses
    assert agent_route not in stranger_recorder.responses
    assert agent_path not in {e.path for e in stranger_entries}

    for user_id, role in ((RUNNER, Role.CONTRIBUTOR), (ADMIN, Role.ADMIN)):
        recorder = _Recorder(session, reads, Principal(user_id=user_id, role=role))
        entries = await _stage_trial(recorder, regraded.trial_id, ())
        assert agent_route in recorder.responses
        assert [row["path"] for row in recorder.responses[agent_route]["files"]] == [
            f"{SOURCE}/image-build-environment.jsonl"
        ]
        assert agent_path in {e.path for e in entries}
        bucket = await regraded_outputs(None, "agent")
        (staged,) = [e for e in entries if e.path == agent_path]
        assert await bucket.get_bytes(staged.digest) == BUILD_LOG


async def test_staging_a_group_records_the_trials_behind_its_values(
    session, users, api_app
) -> None:
    """A group's values include a regrade whose job is outside its lineage, so staging
    records the group's trials as it reads the group, the regrade among them."""
    from run_groups_api_support import USER
    from test_run_group_visibility import _add_local_regrade, _group_with_local_source

    from ge_api.plugin_inputs import recorded_ids, staged_trials

    group, task, _job, source, _voids = await _group_with_local_source(
        session, rewards=(0.9,), void_count=0
    )
    _regrade, regrade = await _add_local_regrade(
        session, task, source, owner_only=False
    )
    await session.commit()
    seen: dict[str, Any] = {}

    await record_inputs(
        session,
        _reads(api_app, None),
        Principal(user_id=USER, role=Role.CONTRIBUTOR),
        AnalysisTargetSpec(kind=AnalysisTarget.RUN_GROUP, group_id=group.group_id),
        RUN_ANALYSIS,
        seen=seen,
    )

    assert regrade.trial_id not in recorded_ids(seen, "/trials/")
    assert set(staged_trials(seen)) == {source.trial_id, regrade.trial_id}
