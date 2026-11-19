"""#2281: a regraded trial's agent-tree folder, where a failed image build leaves its
log, is served by the run folder routes and named by the build-logs route."""

from __future__ import annotations

import io
import json
import tarfile
from datetime import UTC, datetime
from pathlib import Path

import sqlalchemy as sa
from test_trial_artifacts_api import ADMIN, RUNNER, STRANGER, _private, _run, _task

from ge_api.db.tables import JobProviderPhase, JobSubmission
from ge_api.services.run_outputs import LaneOutputUnavailable
from ge_api.testing import as_user
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.models.task import TaskVisibility

SOURCE = "sha256-1ba43482fd460a649cb67fb94__qptkoUT"
GRADED = "sha256-1ba43482fd460a649cb67fb94__k8htxN3"
BUILD_LOG = b'{"event":"buildx","status":"failed","exit":1}\n'
GRADER_LOG = b'{"event":"buildx","role":"tests","status":"ok"}\n'


def _file(path: Path, body: str | bytes) -> None:
    """Write one private run file, as the runner leaves it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(body, bytes):
        path.write_bytes(body)
    else:
        path.write_text(body)
    _private(path)


def _phase_trees(
    root: Path, job_id: str, *, grader_log: bool = False
) -> tuple[Path, Path]:
    """The agent tree whose image build failed and the grader tree that regraded it,
    shaped like job c6f11ee3's two shipped trees; *grader_log* adds the grader's own."""
    agent = root / "agent-tree"
    source = agent / "jobs" / job_id / SOURCE
    _file(source / "image-build-environment.jsonl", BUILD_LOG)
    _file(
        source / "exception.txt",
        "TaskImageBuildError: environment: docker buildx failed",
    )
    _file(agent / "jobs" / job_id / "harbor.log", "agent phase\n")
    grader = root / "grader-tree"
    graded = grader / "jobs" / job_id / GRADED
    _file(
        graded / "exception.txt", "RegradeError: collection failed in the source trial"
    )
    _file(graded / "trial.log", "Trial failed\n")
    if grader_log:
        _file(graded / "image-build-tests.jsonl", GRADER_LOG)
    _file(grader / "jobs" / job_id / "harbor.log", "grader phase\n")
    return agent, grader


async def _regraded_trial(
    session,
    tmp_path: Path,
    api_app,
    *,
    source: bool = True,
    name: str = "buildx",
    grader_log: bool = False,
    agent_tree: bool = True,
):
    """A gcpbatch trial whose grader regraded *SOURCE* from the job's agent tree;
    without *agent_tree* only its grader tree ships, as for a regrade-only job."""
    task = await _task(session, name=name, visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task, trial_name=GRADED)
    job = await session.get(JobSubmission, trial.job_id)
    assert job is not None
    agent, grader = _phase_trees(
        tmp_path / "trees", str(job.job_id), grader_log=grader_log
    )
    bucket = LocalFileStorage(tmp_path / "lane-bucket")
    for phase, tree in (("agent", agent), ("grader", grader)):
        if phase == "agent" and not agent_tree:
            continue
        shipped = await bucket.put_dir_layered(tree)
        session.add(
            JobProviderPhase(
                job_id=job.job_id,
                phase=phase,
                provider="gcpbatch",
                external_job_name=f"ge-{phase}",
                output_digest=shipped.digest,
            )
        )
    job.environment = "gcpbatch"
    job.output_dir = str(tmp_path / "never-on-this-host" / "grader" / "jobs" / "x")
    path = f"/work/source/jobs/{job.job_id}/{SOURCE}"
    trial.harbor_payload = (
        {"config": {"source_trial": {"path": path}}} if source else {"config": {}}
    )
    # A RegradeError trial is a finished one, as the grader indexes it.
    trial.exception_type = "RegradeError"
    trial.finished_at = datetime(2026, 11, 18, 21, 4, tzinfo=UTC)
    await session.flush()

    async def lane_output_storage(job, phase: str):
        """The job's lane bucket, which holds both phase trees."""
        return bucket

    api_app.state.lane_output_storage = lane_output_storage
    return trial


async def test_the_agent_tree_build_log_is_listed_previewed_and_downloaded(
    client, session, users, tmp_path, api_app
) -> None:
    """Job c6f11ee3: the build log sits only in the agent tree the grader regraded."""
    trial = await _regraded_trial(session, tmp_path, api_app)
    base = f"/trials/{trial.trial_id}/files"
    agent = {"phase": "agent"}
    try:
        listing = await client.get(
            base, params={**agent, "directory": SOURCE}, headers=as_user(RUNNER)
        )
        preview = await client.get(
            f"{base}/content",
            params={**agent, "path": f"{SOURCE}/image-build-environment.jsonl"},
            headers=as_user(RUNNER),
        )
        download = await client.get(
            f"{base}/download",
            params={**agent, "path": f"{SOURCE}/image-build-environment.jsonl"},
            headers=as_user(RUNNER),
        )
        grader = await client.get(
            base, params={"directory": ""}, headers=as_user(RUNNER)
        )
    finally:
        del api_app.state.lane_output_storage

    assert listing.status_code == 200, listing.text
    assert sorted(row["path"] for row in listing.json()["files"]) == [
        f"{SOURCE}/exception.txt",
        f"{SOURCE}/image-build-environment.jsonl",
    ]
    assert preview.status_code == 200, preview.text
    assert preview.json()["text"] == BUILD_LOG.decode()
    assert download.status_code == 200, download.text
    assert download.content == BUILD_LOG
    # Without the choice the folder stays the grader's, as before.
    assert grader.status_code == 200, grader.text
    assert grader.json()["directories"] == [GRADED]


async def test_the_agent_folder_archive_packs_the_agent_trees_build_log(
    client, session, users, tmp_path, api_app
) -> None:
    """The agent folder's Download folder packs the agent tree, not the grader's."""
    trial = await _regraded_trial(session, tmp_path, api_app)
    try:
        response = await client.get(
            f"/trials/{trial.trial_id}/files/archive",
            params={"phase": "agent"},
            headers=as_user(RUNNER),
        )
    finally:
        del api_app.state.lane_output_storage

    assert response.status_code == 200, response.text
    with tarfile.open(fileobj=io.BytesIO(response.content), mode="r:gz") as archive:
        files = {m.name: m for m in archive.getmembers() if m.isfile()}
        log = [
            n for n in files if n.endswith(f"{SOURCE}/image-build-environment.jsonl")
        ]
        assert len(log) == 1, sorted(files)
        packed = archive.extractfile(files[log[0]])
        assert packed is not None and packed.read() == BUILD_LOG
    assert not [name for name in files if GRADED in name]


async def test_the_build_logs_route_names_the_log_in_either_tree(
    client, session, users, tmp_path, api_app
) -> None:
    """The run group's error box asks this route which build logs a trial left."""
    trial = await _regraded_trial(session, tmp_path, api_app, grader_log=True)
    try:
        response = await client.get(
            f"/trials/{trial.trial_id}/files/build-logs", headers=as_user(RUNNER)
        )
    finally:
        del api_app.state.lane_output_storage

    assert response.status_code == 200, response.text
    assert [
        (row["phase"], row["path"], row["size_bytes"]) for row in response.json()
    ] == [
        (None, f"{GRADED}/image-build-tests.jsonl", len(GRADER_LOG)),
        ("agent", f"{SOURCE}/image-build-environment.jsonl", len(BUILD_LOG)),
    ]


async def test_one_unreadable_tree_fails_the_whole_build_log_list(
    client, session, users, tmp_path, api_app
) -> None:
    """A list missing one tree would look complete, so an agent tree outage is a 503."""
    trial = await _regraded_trial(session, tmp_path, api_app, grader_log=True)
    bucket = await api_app.state.lane_output_storage(None, "grader")

    async def agent_tree_down(job, phase: str):
        """The grader tree reads; the agent tree's lane bucket is unreachable."""
        if phase == "agent":
            raise LaneOutputUnavailable("agent lane bucket unreachable")
        return bucket

    api_app.state.lane_output_storage = agent_tree_down
    try:
        response = await client.get(
            f"/trials/{trial.trial_id}/files/build-logs", headers=as_user(RUNNER)
        )
    finally:
        del api_app.state.lane_output_storage

    assert response.status_code == 503, response.text


async def test_a_missing_agent_tree_never_falls_back_to_the_jobs_own_folder(
    client, session, users, tmp_path, api_app
) -> None:
    """The job's `output_dir` is never the agent tree, so a missing one is a miss."""
    trial = await _regraded_trial(session, tmp_path, api_app)
    job = await session.get(JobSubmission, trial.job_id)
    assert job is not None
    local = tmp_path / "local-output"
    _file(local / "harbor.log", "grader phase\n")
    _file(local / SOURCE / "stray.txt", "a same-named folder in another tree\n")
    # A build log in that folder, so a build-logs fallback to it would list a row.
    _file(local / SOURCE / "image-build-environment.jsonl", BUILD_LOG)
    job.output_dir = str(local)
    # A real tree digest the lane bucket does not hold: the agent tree is gone.
    gone = await LocalFileStorage(tmp_path / "elsewhere").put_dir_layered(local)
    phase = await session.scalar(
        sa.select(JobProviderPhase).where(
            JobProviderPhase.job_id == job.job_id, JobProviderPhase.phase == "agent"
        )
    )
    assert phase is not None
    phase.output_digest = gone.digest
    await session.flush()
    try:
        listing = await client.get(
            f"/trials/{trial.trial_id}/files",
            params={"phase": "agent", "directory": SOURCE},
            headers=as_user(RUNNER),
        )
        logs = await client.get(
            f"/trials/{trial.trial_id}/files/build-logs", headers=as_user(RUNNER)
        )
    finally:
        del api_app.state.lane_output_storage

    assert listing.status_code == 404, listing.text
    # A gone tree is a miss on the build-logs list too, never a 503 (PR 445 B7).
    assert logs.status_code == 200, logs.text
    assert logs.json() == []


async def test_a_regrade_whose_job_shipped_no_agent_tree_offers_no_agent_folder(
    client, session, users, tmp_path, api_app
) -> None:
    """A source path with no agent digest offers no agent folder, and a same-named
    folder in the job's own `output_dir` is never served as the agent tree."""
    trial = await _regraded_trial(session, tmp_path, api_app, agent_tree=False)
    job = await session.get(JobSubmission, trial.job_id)
    assert job is not None
    local = tmp_path / "local-output"
    _file(local / "harbor.log", "grader phase\n")
    _file(local / SOURCE / "stray.txt", "a same-named folder in another tree\n")
    job.output_dir = str(local)
    await session.flush()
    try:
        detail = await client.get(f"/trials/{trial.trial_id}", headers=as_user(RUNNER))
        listing = await client.get(
            f"/trials/{trial.trial_id}/files",
            params={"phase": "agent", "directory": SOURCE},
            headers=as_user(RUNNER),
        )
    finally:
        del api_app.state.lane_output_storage

    assert detail.status_code == 200, detail.text
    assert detail.json()["agent_phase_folder"] is False
    assert listing.status_code == 404, listing.text


async def test_the_detail_offers_the_agent_folder_only_for_a_regraded_trial(
    client, session, users, tmp_path, api_app
) -> None:
    """A trial with no regrade source has no agent folder, and the route says 404."""
    regraded = await _regraded_trial(session, tmp_path / "a", api_app)
    plain = await _regraded_trial(
        session, tmp_path / "b", api_app, source=False, name="plain"
    )
    try:
        offered = await client.get(
            f"/trials/{regraded.trial_id}", headers=as_user(RUNNER)
        )
        absent = await client.get(f"/trials/{plain.trial_id}", headers=as_user(RUNNER))
        refused = await client.get(
            f"/trials/{plain.trial_id}/files",
            params={"phase": "agent"},
            headers=as_user(RUNNER),
        )
    finally:
        del api_app.state.lane_output_storage

    assert offered.json()["agent_phase_folder"] is True
    assert absent.json()["agent_phase_folder"] is False
    assert refused.status_code == 404, refused.text


async def test_the_agent_folder_is_the_submitters_and_an_admins_only(
    client, session, users, tmp_path, api_app
) -> None:
    """The agent folder keeps the run folder's own readers (PR 445 C5)."""
    trial = await _regraded_trial(session, tmp_path, api_app)
    params = {"phase": "agent", "directory": SOURCE}
    try:
        stranger = await client.get(
            f"/trials/{trial.trial_id}/files", params=params, headers=as_user(STRANGER)
        )
        logs = await client.get(
            f"/trials/{trial.trial_id}/files/build-logs", headers=as_user(STRANGER)
        )
        admin = await client.get(
            f"/trials/{trial.trial_id}/files", params=params, headers=as_user(ADMIN)
        )
    finally:
        del api_app.state.lane_output_storage

    assert (stranger.status_code, logs.status_code) == (404, 404)
    assert admin.status_code == 200, admin.text
    assert json.dumps(admin.json()).count("image-build-environment.jsonl") == 1


async def test_a_phase_other_than_agent_is_refused_as_a_bad_parameter(
    client, session, users, tmp_path, api_app
) -> None:
    """Review (2026-11-18): `?phase=grader` is a bad parameter, not a missing trial."""
    trial = await _regraded_trial(session, tmp_path, api_app)
    base = f"/trials/{trial.trial_id}/files"
    path = {"path": f"{SOURCE}/image-build-environment.jsonl"}
    try:
        refused = [
            await client.get(
                url, params={"phase": "grader", **extra}, headers=as_user(RUNNER)
            )
            for url, extra in (
                (base, {}),
                (f"{base}/content", path),
                (f"{base}/download", path),
                (f"{base}/archive", {}),
            )
        ]
    finally:
        del api_app.state.lane_output_storage

    assert [response.status_code for response in refused] == [422] * 4
