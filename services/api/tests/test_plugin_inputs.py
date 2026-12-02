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






