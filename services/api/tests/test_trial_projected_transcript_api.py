"""181: a retained trial's single-agent-step trajectory (goose's shape at any size)
re-folds through `/trials/{id}/artifacts/projected-transcript`; other shapes 404."""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Job, JobSubmission, Task, Trial
from ge_api.services.trial_artifacts import (
    MAX_ARTIFACT_BYTES,
    ResolvedTrialArtifacts,
    SnapshotLease,
)
from ge_api.testing import as_user
from ge_core.models.market import CredentialSource
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.native_projection_registry import agent_log_name
from ge_core.ports.runner import RunStatus

RUNNER = "dev-contributor"
STRANGER = "dev-reviewer"

_GOOSE_TRANSCRIPT = (
    Path(__file__).parents[3]
    / "packages"
    / "ge-core"
    / "tests"
    / "fixtures"
    / "goose-1.49-stream.jsonl"
).read_text()


@pytest.mark.asyncio
async def test_cancelled_projection_wait_releases_resolved_snapshot_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ge_api.routers.trials as router

    handle = (tmp_path / "lease").open("a+b")
    resolved = ResolvedTrialArtifacts(
        trial_id=uuid4(),
        trial_dir=tmp_path,
        job_dir=tmp_path,
        agent_name="goose",
        snapshot_lease=SnapshotLease(handle),
    )
    resolved_ready = asyncio.Event()

    async def resolve(*_args, **_kwargs):
        resolved_ready.set()
        return resolved

    monkeypatch.setattr(router, "_resolve_trial_artifacts", resolve)
    monkeypatch.setattr(router, "_PROJECTION_SLOTS", asyncio.Semaphore(0))
    request = asyncio.create_task(
        router.get_trial_projected_transcript(
            None, None, None, None, None, None, None, resolved.trial_id
        )
    )
    await resolved_ready.wait()
    await asyncio.sleep(0)
    request.cancel()

    with pytest.raises(asyncio.CancelledError):
        await request
    assert handle.closed


@pytest.mark.asyncio
async def test_cancelled_artifact_read_drains_worker_before_releasing_lease(
    tmp_path: Path,
) -> None:
    import ge_api.routers.trials as router

    handle = (tmp_path / "lease").open("a+b")
    resolved = ResolvedTrialArtifacts(
        trial_id=uuid4(),
        trial_dir=tmp_path,
        job_dir=tmp_path,
        agent_name="goose",
        snapshot_lease=SnapshotLease(handle),
    )
    started = threading.Event()
    release = threading.Event()

    def reader(_resolved: ResolvedTrialArtifacts) -> None:
        started.set()
        release.wait()
        assert not handle.closed

    request = asyncio.create_task(router._read_resolved_artifact(resolved, reader))
    assert await asyncio.to_thread(started.wait, 1)
    request.cancel()
    await asyncio.sleep(0)
    assert not handle.closed
    release.set()

    with pytest.raises(asyncio.CancelledError):
        await request
    assert handle.closed


def _digest(seed: str) -> str:
    import hashlib

    return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()


async def _task(session: AsyncSession, *, name: str) -> Task:
    task = Task(
        org="acme",
        name=name,
        version=1,
        digest=_digest(name),
        contributor_id=RUNNER,
        title=name.title(),
        domain="office",
        difficulty="medium",
        state=ReviewState.DRAFT,
        provenance=TaskProvenance.CONTRIBUTED,
    )
    task.visibility = TaskVisibility.PRIVATE
    session.add(task)
    await session.flush()
    return task


def _write_trial(
    root: Path,
    job_id: UUID,
    trial_name: str,
    *,
    agent_name: str,
    trajectory_step_bytes: int,
    structured: bool = False,
) -> Path:
    job_dir = root / str(job_id)
    output_dir = job_dir / "jobs" / str(job_id)
    trial_dir = output_dir / trial_name
    (trial_dir / "agent").mkdir(parents=True)
    (trial_dir / "verifier").mkdir(parents=True)
    (job_dir / "harbor.log").write_text("harbor: launching trial\n")
    (job_dir / "harbor.log").chmod(0o600)
    # The file the harness really writes: `agent/cline.txt` for cline-cli.
    transcript = trial_dir / "agent" / agent_log_name(agent_name)
    transcript.write_text(_GOOSE_TRANSCRIPT)
    transcript.chmod(0o600)
    trajectory = trial_dir / "agent" / "trajectory.json"
    trajectory.write_text(
        json.dumps(
            {
                "schema_version": "ATIF-v1.2",
                "agent": {"name": agent_name, "model_name": None, "extra": {}},
                "steps": (
                    [
                        {"step_id": 1, "source": "user", "message": "do the task"},
                        {"step_id": 2, "source": "agent", "message": "done"},
                    ]
                    if structured
                    else [
                        {
                            "step_id": 1,
                            "source": "agent",
                            "message": "x" * trajectory_step_bytes,
                        }
                    ]
                ),
            }
        )
    )
    trajectory.chmod(0o600)
    return output_dir


async def _run(
    session: AsyncSession,
    tmp_path: Path,
    *,
    task: Task,
    agent_name: str,
    trajectory_step_bytes: int,
    trial_name: str = "widget__abc1234",
    structured: bool = False,
) -> Trial:
    job_id = uuid4()
    output_dir = _write_trial(
        tmp_path,
        job_id,
        trial_name,
        agent_name=agent_name,
        trajectory_step_bytes=trajectory_step_bytes,
        structured=structured,
    )
    session.add(
        JobSubmission(
            job_id=job_id,
            task_id=task.task_id,
            env=[],
            credentials=[],
            submitted_by=RUNNER,
            status=RunStatus.SUCCEEDED,
            environment="docker",
            harbor_job_config={},
            output_dir=str(output_dir),
            external_ref="4242",
        )
    )
    await session.flush()
    session.add(Job(job_id=job_id, n_total_trials=1))
    await session.flush()
    trial = Trial(
        trial_id=uuid4(),
        job_id=job_id,
        trial_name=trial_name,
        trial_uri=f"file://{output_dir}/{trial_name}",
        task_id=task.task_id,
        task_name=f"acme/{task.name}",
        task_digest=task.digest,
        agent_name=agent_name,
        model_name="unknown",
        model_provider="openrouter",
        cost_usd=None,
        submitted_by=RUNNER,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    session.add(trial)
    await session.flush()
    return trial


async def test_oversize_single_step_goose_trial_projects_structured(
    client, session, users, tmp_path
) -> None:
    task = await _task(session, name="goose-oversize")
    trial = await _run(
        session,
        tmp_path,
        task=task,
        agent_name="goose",
        trajectory_step_bytes=MAX_ARTIFACT_BYTES + 1,
    )

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/projected-transcript",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["agent"]["name"] == "goose"
    assert body["agent"]["model_name"] == (
        "openrouter/inclusionai/ling-3.0-flash-fin:free"
    )
    sources = [step["source"] for step in body["steps"]]
    assert "agent" in sources
    assert sources[0] == "system"
    assert all("{" not in (step["message"] or "") for step in body["steps"])


async def test_a_single_step_goose_trajectory_under_the_cap_still_projects(
    client, session, users, tmp_path
) -> None:
    """A 2 MB goose run rendered as one raw terminal blob (2026-09-13, GCP
    trial 945fa7c1): the fold must not depend on the document being oversize."""
    task = await _task(session, name="goose-small")
    trial = await _run(
        session,
        tmp_path,
        task=task,
        agent_name="goose",
        trajectory_step_bytes=2 * 1024 * 1024,
    )

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/projected-transcript",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 200, response.text
    sources = [step["source"] for step in response.json()["steps"]]
    assert sources[0] == "system" and "agent" in sources


async def test_the_fold_carries_the_sealed_metadata(
    client, session, users, tmp_path
) -> None:
    """Devin (PR 359): cost and token totals live in the sealed document's
    `final_metrics`; the fold must ship them, or the Transcript tab loses them."""
    task = await _task(session, name="goose-metadata")
    trial = await _run(
        session, tmp_path, task=task, agent_name="goose", trajectory_step_bytes=64
    )
    path = _trajectory_json(trial)
    sealed = json.loads(path.read_text())
    sealed["session_id"] = "sealed-session"
    sealed["final_metrics"] = {"total_steps": 1, "total_cost_usd": 0.42}
    path.write_text(json.dumps(sealed))

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/projected-transcript",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["session_id"] == "sealed-session"
    assert body["final_metrics"]["total_cost_usd"] == 0.42
    assert len(body["steps"]) > 1


async def test_a_structured_trajectory_is_never_projected(
    client, session, users, tmp_path
) -> None:
    """Only the one-agent-step shape is re-folded; a real multi-step ATIF is
    the evidence and stays untouched."""
    task = await _task(session, name="goose-structured")
    trial = await _run(
        session,
        tmp_path,
        task=task,
        agent_name="goose",
        trajectory_step_bytes=10,
        structured=True,
    )

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/projected-transcript",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 404, response.text


async def test_agent_without_a_registered_projector_is_not_eligible(
    client, session, users, tmp_path
) -> None:
    """A raw-tier harness (no `agent/<name>.txt` of its own) is never re-folded."""
    task = await _task(session, name="unregistered-oversize")
    trial = await _run(
        session,
        tmp_path,
        task=task,
        agent_name="terminus-2",
        trajectory_step_bytes=MAX_ARTIFACT_BYTES + 1,
    )

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/projected-transcript",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 404, response.text


async def test_a_universally_projected_agent_folds_with_its_name(
    client, session, users, tmp_path
) -> None:
    """Every harness on the universal projector (414) is eligible, and the
    document names the harness; the gate found a 500 here on antigravity-cli."""
    task = await _task(session, name="universal-oversize")
    trial = await _run(
        session,
        tmp_path,
        task=task,
        agent_name="antigravity-cli",
        trajectory_step_bytes=MAX_ARTIFACT_BYTES + 1,
    )

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/projected-transcript",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["agent"]["name"] == "antigravity-cli"
    assert body["steps"]


async def test_a_harness_with_a_mapped_log_name_folds_from_its_own_file(
    client, session, users, tmp_path
) -> None:
    """cline-cli writes `agent/cline.txt`; the refold must open that file, not
    `agent/cline-cli.txt` (Codex, 417 round 3)."""
    task = await _task(session, name="mapped-log-oversize")
    trial = await _run(
        session,
        tmp_path,
        task=task,
        agent_name="cline-cli",
        trajectory_step_bytes=MAX_ARTIFACT_BYTES + 1,
    )

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/projected-transcript",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["agent"]["name"] == "cline-cli"
    assert body["steps"]


async def test_a_stranger_cannot_read_a_private_trials_projected_transcript(
    client, session, users, tmp_path
) -> None:
    task = await _task(session, name="goose-private")
    trial = await _run(
        session,
        tmp_path,
        task=task,
        agent_name="goose",
        trajectory_step_bytes=MAX_ARTIFACT_BYTES + 1,
    )

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/projected-transcript",
        headers=as_user(STRANGER),
    )

    assert response.status_code == 404, response.text


def _goose_txt(trial: Trial) -> Path:
    return Path(trial.trial_uri.removeprefix("file://")) / "agent" / "goose.txt"


async def test_a_projection_limit_failure_falls_back_to_not_eligible(
    client, session, users, tmp_path
) -> None:
    """One line above the supported oversize limit raises inside the projector;
    the route answers 404 so the client keeps its tail view (PR 243, Codex P1)."""
    from ge_core.codex_projection import MAX_SUPPORTED_OVERSIZED_LINE_BYTES

    task = await _task(session, name="goose-unprojectable")
    trial = await _run(
        session,
        tmp_path,
        task=task,
        agent_name="goose",
        trajectory_step_bytes=MAX_ARTIFACT_BYTES + 1,
    )
    import json

    huge = json.dumps(
        {
            "type": "message",
            "message": {
                "id": "gen-huge",
                "role": "assistant",
                "created": 1,
                "content": [
                    {
                        "type": "text",
                        "text": "x" * (MAX_SUPPORTED_OVERSIZED_LINE_BYTES + 1),
                    }
                ],
            },
        }
    )
    _goose_txt(trial).write_text(huge + "\n")

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/projected-transcript",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 404, response.text


async def test_codex_is_never_projected_from_its_raw_floor_file(
    client, session, users, tmp_path
) -> None:
    """Codex has a projector but its structured source is the rollout tree, not
    `agent/codex.txt`; projecting the floor file would yield an empty document."""
    task = await _task(session, name="codex-oversize")
    trial = await _run(
        session,
        tmp_path,
        task=task,
        agent_name="codex",
        trajectory_step_bytes=MAX_ARTIFACT_BYTES + 1,
    )

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/projected-transcript",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 404, response.text


async def test_a_line_separator_inside_a_json_string_is_not_a_record_boundary(
    client, session, users, tmp_path
) -> None:
    import json

    task = await _task(session, name="goose-u2028")
    trial = await _run(
        session,
        tmp_path,
        task=task,
        agent_name="goose",
        trajectory_step_bytes=MAX_ARTIFACT_BYTES + 1,
    )
    event = json.dumps(
        {
            "type": "message",
            "message": {
                "id": "gen-1",
                "role": "assistant",
                "created": 1,
                "content": [{"type": "text", "text": "first\u2028second"}],
            },
        },
        ensure_ascii=False,
    )
    _goose_txt(trial).write_text("goose is ready\n" + event + "\n", encoding="utf-8")

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/projected-transcript",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 200, response.text
    steps = response.json()["steps"]
    assert [step["source"] for step in steps] == ["system", "agent"]
    assert steps[1]["message"] == "first\u2028second"


async def test_projection_is_cached_by_artifact_identity(
    client, session, users, tmp_path, monkeypatch
) -> None:
    """The second request for an unchanged transcript never re-reads the file
    (PR 243, Codex security finding: repeated 30 MB re-folds were a cheap DoS)."""
    import ge_api.services.trial_artifacts as module

    module._PROJECTION_CACHE.clear()
    reads: list[int] = []
    real_read = module._read_exact

    def counting_read(descriptor, file_stat):
        reads.append(file_stat.st_size)
        return real_read(descriptor, file_stat)

    monkeypatch.setattr(module, "_read_exact", counting_read)
    task = await _task(session, name="goose-cached")
    trial = await _run(
        session,
        tmp_path,
        task=task,
        agent_name="goose",
        trajectory_step_bytes=MAX_ARTIFACT_BYTES + 1,
    )

    first = await client.get(
        f"/trials/{trial.trial_id}/artifacts/projected-transcript",
        headers=as_user(RUNNER),
    )
    second = await client.get(
        f"/trials/{trial.trial_id}/artifacts/projected-transcript",
        headers=as_user(RUNNER),
    )

    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    goose_size = _goose_txt(trial).stat().st_size
    assert reads.count(goose_size) == 1


async def test_projected_output_is_scrubbed(client, session, users, tmp_path) -> None:
    """Scrubbing moved from the whole source to the projected output; a secret
    printed by the agent must still never leave the server."""
    import json

    task = await _task(session, name="goose-secret")
    trial = await _run(
        session,
        tmp_path,
        task=task,
        agent_name="goose",
        trajectory_step_bytes=MAX_ARTIFACT_BYTES + 1,
    )
    secret = "sk-proj-" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0"
    event = json.dumps(
        {
            "type": "message",
            "message": {
                "id": "gen-9",
                "role": "assistant",
                "created": 1,
                "content": [{"type": "text", "text": f"the key is {secret} ok"}],
            },
        }
    )
    _goose_txt(trial).write_text(event + "\n")

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/projected-transcript",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 200, response.text
    assert secret not in response.text
    assert "the key is" in response.text


def _trajectory_json(trial: Trial) -> Path:
    return Path(trial.trial_uri.removeprefix("file://")) / "agent" / "trajectory.json"


async def test_a_multi_step_trajectory_above_the_parse_cap_is_not_eligible(
    client, session, users, tmp_path, monkeypatch
) -> None:
    """Above the projectable cap the shape cannot be established cheaply, so the
    trial is not eligible at all (PR 243, Codex: fail closed, no marker heuristic)."""
    import json

    import ge_api.services.trial_artifacts as module

    module._PROJECTION_CACHE.clear()
    monkeypatch.setattr(
        module, "MAX_PROJECTABLE_TRANSCRIPT_BYTES", MAX_ARTIFACT_BYTES + 50
    )
    task = await _task(session, name="goose-multistep-huge")
    trial = await _run(
        session,
        tmp_path,
        task=task,
        agent_name="goose",
        trajectory_step_bytes=MAX_ARTIFACT_BYTES + 1,
    )
    steps = [
        {"step_id": i, "source": "agent", "message": "m" * (MAX_ARTIFACT_BYTES // 2)}
        for i in (1, 2, 3)
    ]
    _trajectory_json(trial).write_text(
        json.dumps(
            {"schema_version": "ATIF-v1.2", "agent": {"name": "goose"}, "steps": steps}
        )
    )

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/projected-transcript",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 404, response.text


async def test_a_deeply_nested_trajectory_is_not_eligible_rather_than_a_500(
    client, session, users, tmp_path
) -> None:
    import ge_api.services.trial_artifacts as module

    module._PROJECTION_CACHE.clear()
    task = await _task(session, name="goose-nested")
    trial = await _run(
        session,
        tmp_path,
        task=task,
        agent_name="goose",
        trajectory_step_bytes=MAX_ARTIFACT_BYTES + 1,
    )
    depth = 200_000
    _trajectory_json(trial).write_text(
        "[" * depth + "]" * depth + " " * MAX_ARTIFACT_BYTES
    )

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/projected-transcript",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 404, response.text


async def test_a_single_step_trajectory_above_the_parse_cap_is_not_eligible(
    client, session, users, tmp_path, monkeypatch
) -> None:
    """Even a genuine one-step trajectory above the cap fails closed: the old
    marker count let a crafted document pass without parsing (PR 243, Codex)."""
    import ge_api.services.trial_artifacts as module

    module._PROJECTION_CACHE.clear()
    monkeypatch.setattr(
        module, "MAX_PROJECTABLE_TRANSCRIPT_BYTES", MAX_ARTIFACT_BYTES + 50
    )
    task = await _task(session, name="goose-single-huge")
    trial = await _run(
        session,
        tmp_path,
        task=task,
        agent_name="goose",
        trajectory_step_bytes=MAX_ARTIFACT_BYTES + 100,
    )

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/projected-transcript",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 404, response.text


async def test_a_cached_projection_does_not_reparse_the_trajectory(
    client, session, users, tmp_path, monkeypatch
) -> None:
    """The cache is consulted before the sealed trajectory is re-read: a hit
    costs two stats, not a multi-megabyte parse (PR 243, Codex)."""
    import ge_api.services.trial_artifacts as module

    module._PROJECTION_CACHE.clear()
    shape_checks: list[Path] = []
    real_check = module._single_agent_step_trajectory

    def counting_check(trial_dir: Path) -> bool:
        shape_checks.append(trial_dir)
        return real_check(trial_dir)

    monkeypatch.setattr(module, "_single_agent_step_trajectory", counting_check)
    task = await _task(session, name="goose-cached-shape")
    trial = await _run(
        session,
        tmp_path,
        task=task,
        agent_name="goose",
        trajectory_step_bytes=MAX_ARTIFACT_BYTES + 1,
    )
    url = f"/trials/{trial.trial_id}/artifacts/projected-transcript"

    first = await client.get(url, headers=as_user(RUNNER))
    second = await client.get(url, headers=as_user(RUNNER))

    assert first.status_code == second.status_code == 200
    assert len(shape_checks) == 1


async def test_a_rewritten_trajectory_invalidates_the_cached_projection(
    client, session, users, tmp_path
) -> None:
    """The cache key carries the trajectory's identity too: shrinking it to a
    normal multi-step document must not keep serving the fold (PR 243, Codex)."""
    import ge_api.services.trial_artifacts as module

    module._PROJECTION_CACHE.clear()
    task = await _task(session, name="goose-trajectory-swap")
    trial = await _run(
        session,
        tmp_path,
        task=task,
        agent_name="goose",
        trajectory_step_bytes=MAX_ARTIFACT_BYTES + 1,
    )
    url = f"/trials/{trial.trial_id}/artifacts/projected-transcript"
    assert (await client.get(url, headers=as_user(RUNNER))).status_code == 200

    _trajectory_json(trial).write_text(
        json.dumps(
            {
                "schema_version": "ATIF-v1.2",
                "agent": {"name": "goose"},
                "steps": [
                    {"step_id": 1, "source": "user", "message": "do the task"},
                    {"step_id": 2, "source": "agent", "message": "done"},
                ],
            }
        )
    )

    response = await client.get(url, headers=as_user(RUNNER))
    assert response.status_code == 404, response.text


async def test_an_invalid_utf8_transcript_is_not_eligible(
    client, session, users, tmp_path
) -> None:
    """Bytes that are not UTF-8 are altered evidence, not replacement characters
    (PR 243, Codex): the strict decode fails and the tail-and-download view stays."""
    import ge_api.services.trial_artifacts as module

    module._PROJECTION_CACHE.clear()
    task = await _task(session, name="goose-bad-utf8")
    trial = await _run(
        session,
        tmp_path,
        task=task,
        agent_name="goose",
        trajectory_step_bytes=MAX_ARTIFACT_BYTES + 1,
    )
    _goose_txt(trial).write_bytes(_GOOSE_TRANSCRIPT.encode() + b"\xff\xfe\n")

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/projected-transcript",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 404, response.text


def test_projection_cache_is_bounded_by_bytes_not_only_entries() -> None:
    """Sixteen large documents must not pin hundreds of MiB per worker (PR 243,
    Macroscope): the cache evicts by serialized size too."""
    from ge_api.services.trial_artifacts import (
        ProjectedTranscriptAgent,
        ProjectedTranscriptRead,
        _ProjectionCache,
    )

    cache = _ProjectionCache(capacity=16, max_bytes=5_000)
    document = ProjectedTranscriptRead(
        schema_version="ATIF-v1.7-preview",
        agent=ProjectedTranscriptAgent(
            name="goose", version=None, model_name=None, extra={}
        ),
        steps=[{"step_id": 1, "source": "agent", "message": "m" * 1_500}],
    )
    for index in range(6):
        cache.put((f"trial-{index}", (1, 1), (1, 1)), document)

    assert cache.size_bytes <= 5_000
    assert cache.get(("trial-0", (1, 1), (1, 1))) is None
    assert cache.get(("trial-5", (1, 1), (1, 1))) is not None


async def test_a_projection_with_no_recognized_steps_is_not_eligible(
    client, session, users, tmp_path
) -> None:
    """Valid but unsupported records fold to nothing; an empty fold must not
    replace the bounded tail-and-download view (PR 243, Codex)."""
    import ge_api.services.trial_artifacts as module

    module._PROJECTION_CACHE.clear()
    task = await _task(session, name="goose-unsupported-records")
    trial = await _run(
        session,
        tmp_path,
        task=task,
        agent_name="goose",
        trajectory_step_bytes=MAX_ARTIFACT_BYTES + 1,
    )
    _goose_txt(trial).write_text(
        json.dumps({"type": "status", "status": "thinking"})
        + "\n"
        + json.dumps({"type": "future_block", "payload": {"x": 1}})
        + "\n"
    )

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/projected-transcript",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 404, response.text


async def test_projected_agent_metadata_is_scrubbed(
    client, session, users, tmp_path
) -> None:
    """`metadata.inference.requestedModel` reaches `projection.agent`; a secret
    there must be scrubbed like step text is (PR 243, Codex)."""
    import ge_api.services.trial_artifacts as module

    module._PROJECTION_CACHE.clear()
    task = await _task(session, name="goose-agent-secret")
    trial = await _run(
        session,
        tmp_path,
        task=task,
        agent_name="goose",
        trajectory_step_bytes=MAX_ARTIFACT_BYTES + 1,
    )
    secret = "sk-proj-" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0"
    event = json.dumps(
        {
            "type": "message",
            "message": {
                "id": "gen-1",
                "role": "assistant",
                "created": 1,
                "metadata": {"inference": {"requestedModel": f"model?key={secret}"}},
                "content": [{"type": "text", "text": "hello"}],
            },
        }
    )
    _goose_txt(trial).write_text(event + "\n")

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/projected-transcript",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 200, response.text
    assert secret not in response.text
    assert response.json()["agent"]["model_name"].startswith("model?key=")
