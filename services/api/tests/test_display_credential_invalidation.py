"""Credential changes keep saved transcripts readable and never hide finished runs."""

from datetime import UTC, datetime
from uuid import uuid4

import sqlalchemy as sa
from test_trial_artifacts_api import RUNNER, _run, _task

from ge_api.db.tables import (
    DisplayProjectionJob,
    TrialDisplayProjection,
    UserCredential,
)
from ge_api.services import trial_display
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.task import TaskVisibility


def credential() -> UserCredential:
    """Production-shaped credential metadata with no stored secret; each call is a new
    live credential, so it takes its own label (`uq_user_credentials_live_label`)."""
    token = str(uuid4())
    return UserCredential(
        user_id=RUNNER,
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.API_KEY,
        label=f"rotation-{token[:8]}",
        secret_ref=token,
        fingerprint=token,
        hint="test",
    )


async def _seed_revoked_judge_trial(session, tmp_path, secrets, *, name: str):
    """Create a finished trial whose judge key is revoked alongside a live key."""
    import json
    from pathlib import Path

    from ge_api.db.tables import JobCredential, JobSubmission
    from ge_core.models.credential import CredentialRole

    remaining_live = "Qx7vR2mT9pLw4ZbN8cYh3KdF6sJg1HaEu5Vo0XiM"
    revoked_shaped = "sk-ant-api03-1234567890abcdef1234567890abcdef1234567890abcdef"
    live_ref = await secrets.put(remaining_live)
    session.add(
        UserCredential(
            user_id=RUNNER,
            provider=CredentialProvider.OPENAI,
            kind=CredentialKind.API_KEY,
            label=f"remaining_live_{uuid4().hex[:8]}",
            secret_ref=live_ref,
            fingerprint=str(uuid4()),
            hint="live",
        )
    )
    judge_cred = UserCredential(
        user_id=RUNNER,
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.API_KEY,
        label=f"judge_revoked_{uuid4().hex[:8]}",
        secret_ref="deleted-revoked-blob",
        fingerprint=str(uuid4()),
        hint="sk-ant",
        revoked_at=datetime.now(UTC),
    )
    session.add(judge_cred)
    task = await _task(session, name=name, visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial.finished_at = datetime.now(UTC)
    root = Path(trial.trial_uri.removeprefix("file://"))
    (root / "agent/trajectory.json").write_text(
        json.dumps(
            {
                "schema_version": "ATIF-v1.7",
                "agent": {"name": "codex"},
                "steps": [
                    {
                        "step_id": 1,
                        "source": "agent",
                        "message": f"completed step {revoked_shaped} {remaining_live}",
                    },
                    {"step_id": 2, "source": "agent", "message": "finished"},
                ],
            }
        )
    )
    (root / "verifier").mkdir(exist_ok=True)
    (root / "verifier/reward-details.json").write_text(
        json.dumps(
            {
                "reward": {
                    "score": 1.0,
                    "criteria": [
                        {
                            "id": "c1",
                            "name": "Correctness",
                            "value": 1,
                            "weight": 1,
                            "reasoning": (
                                f"Grader saw {revoked_shaped} and {remaining_live}"
                            ),
                        }
                    ],
                }
            }
        )
    )
    job = await session.get(JobSubmission, trial.job_id)
    assert job is not None
    job.log_redaction_by_pattern = True
    (Path(job.output_dir) / "harbor.log").write_text(
        f"run log {revoked_shaped} {remaining_live}\n"
    )
    await session.flush()
    session.add(
        JobCredential(
            job_id=job.job_id,
            role=CredentialRole.JUDGE,
            credential_id=judge_cred.credential_id,
        )
    )
    await session.flush()
    return trial.trial_id, job.job_id, remaining_live, revoked_shaped


async def test_revoked_judge_key_prepares_ready_transcript_and_reads_grading_and_logs(
    client, api_app, session, users, tmp_path
):
    """STA-115 Ruling 3: revoked judge key keeps transcript, grading, and logs."""
    from contextlib import asynccontextmanager

    from ge_api.services import display_preparation
    from ge_api.testing import as_user

    secrets = api_app.state.services.secrets
    trial_id, job_id, remaining_live, revoked_shaped = await _seed_revoked_judge_trial(
        session, tmp_path, secrets, name="revoked-judge-readable"
    )
    # Seed an exhausted failure so backfill recovery is exercised.
    await display_preparation._record_failure(session, None, trial_id)
    request = await session.scalar(
        sa.select(DisplayProjectionJob).where(DisplayProjectionJob.trial_id == trial_id)
    )
    assert request is not None
    request.attempts = display_preparation.MAX_ATTEMPTS
    request.error = "preparation_failed"
    await session.commit()

    scanned, _ = await display_preparation.backfill_display_jobs(
        session, kind="trial", limit=100
    )
    assert scanned >= 1
    await session.commit()

    @asynccontextmanager
    async def factory():
        """Run display preparation inside the test session."""
        yield session

    assert await display_preparation.prepare_one_display(factory, object(), secrets)
    assert (
        await session.scalar(
            sa.select(DisplayProjectionJob).where(
                DisplayProjectionJob.trial_id == trial_id
            )
        )
        is None
    )

    display = await client.get(f"/trials/{trial_id}/display", headers=as_user(RUNNER))
    assert display.status_code == 200, display.text
    assert display.json()["state"] == "ready"
    rev = display.json()["revision"]
    chunks = await client.get(
        f"/trials/{trial_id}/display/chunks",
        params={"revision": rev},
        headers=as_user(RUNNER),
    )
    assert chunks.status_code == 200, chunks.text
    assert "completed step" in chunks.text
    assert revoked_shaped not in chunks.text
    assert remaining_live not in chunks.text

    grading = await client.get(
        f"/trials/{trial_id}/grading-details", headers=as_user(RUNNER)
    )
    assert grading.status_code == 200, grading.text
    assert grading.json()["status"] == "available"
    assert "Grader saw" in grading.text
    assert revoked_shaped not in grading.text
    assert remaining_live not in grading.text

    logs = await client.get(f"/jobs/{job_id}/logs", headers=as_user(RUNNER))
    assert logs.status_code == 200, logs.text
    assert logs.json()[0]["status"] == "available"
    assert "run log" in (logs.json()[0]["content"] or "")
    assert revoked_shaped not in logs.text
    assert remaining_live not in logs.text


async def test_stranger_cannot_read_revoked_key_trial_routes(
    client, api_app, session, users, tmp_path
):
    """Ruling 5 Guard 1: a stranger still receives 404 on every private trial route."""
    from test_trial_artifacts_api import STRANGER

    from ge_api.testing import as_user

    secrets = api_app.state.services.secrets
    trial_id, job_id, _live, _revoked = await _seed_revoked_judge_trial(
        session, tmp_path, secrets, name="revoked-judge-stranger-404"
    )
    await session.commit()
    await trial_display.save_trial_display(session, trial_id, secrets)
    display = await client.get(f"/trials/{trial_id}/display", headers=as_user(RUNNER))
    assert display.status_code == 200 and display.json()["state"] == "ready"
    rev = display.json()["revision"]

    for path, params in (
        (f"/trials/{trial_id}/display", None),
        (f"/trials/{trial_id}/display/chunks", {"revision": rev}),
        (f"/trials/{trial_id}/grading-details", None),
        (f"/jobs/{job_id}/logs", None),
    ):
        denied = await client.get(path, params=params, headers=as_user(STRANGER))
        assert denied.status_code == 404, (path, denied.status_code, denied.text)


async def _seed_ready_trial(session, tmp_path, secrets, *, name: str):
    """Create a finished trial with saved root and step-1 display projections."""
    import json
    from pathlib import Path

    task = await _task(session, name=name, visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial.finished_at = datetime.now(UTC)
    root = Path(trial.trial_uri.removeprefix("file://"))
    traj = root / "agent/trajectory.json"
    step_path = "steps/step-1/agent/trajectory.json"
    step_traj = root / step_path
    step_traj.parent.mkdir(parents=True, exist_ok=True)
    sample_doc = json.dumps(
        {
            "schema_version": "ATIF-v1.7",
            "agent": {"name": "codex"},
            "steps": [{"step_id": 1, "source": "agent", "message": "saved step"}],
        }
    )
    traj.write_text(sample_doc)
    step_traj.write_text(sample_doc)
    await session.commit()
    await trial_display.save_trial_display(session, trial.trial_id, secrets)
    return task, trial, traj, step_path, step_traj


async def test_credential_change_and_purge_lifecycle_on_ready_transcript(
    client, api_app, session, users, tmp_path
):
    """STA-115: credential changes keep ready transcripts; only run_purge deletes."""
    from pathlib import Path

    from ge_api.db.tables import JobSubmission, User
    from ge_api.testing import as_user

    _, trial, _, _, _ = await _seed_ready_trial(
        session, tmp_path, api_app.state.services.secrets, name="keep-ready-purge"
    )
    trial_id = trial.trial_id
    # The removed legacy services/api/src/ge_api/services/display_scrub.py stays gone.
    assert not (
        Path(__file__).resolve().parents[1] / "src/ge_api/services/display_scrub.py"
    ).exists()

    gen_before = await session.scalar(
        sa.select(User.display_scrub_generation).where(User.user_id == RUNNER)
    )
    cred = credential()
    session.add(cred)
    await session.flush()
    cred.revoked_at = datetime.now(UTC)
    await session.commit()
    gen_after = await session.scalar(
        sa.select(User.display_scrub_generation).where(User.user_id == RUNNER)
    )
    assert gen_after == gen_before
    assert (
        await client.get(f"/trials/{trial_id}/display", headers=as_user(RUNNER))
    ).json()["state"] == "ready"

    job = await session.get(JobSubmission, trial.job_id, populate_existing=True)
    assert job is not None
    job.purged_at = datetime.now(UTC)
    await session.commit()
    assert (
        await session.get(
            TrialDisplayProjection,
            (trial_id, trial_display.DEFAULT_ARTIFACT),
            populate_existing=True,
        )
        is None
    )


async def test_missing_scope_failure_only_after_attempts_exhausted(
    client, api_app, session, users, tmp_path
):
    """_record_failure keeps ready rows; unfinished scopes fail only when exhausted."""
    from ge_api.db.tables import TrialDisplayChunk
    from ge_api.services import display_preparation
    from ge_api.testing import as_user

    _, trial, _, _, _ = await _seed_ready_trial(
        session, tmp_path, api_app.state.services.secrets, name="exhausted-scope"
    )
    trial_id = trial.trial_id
    await display_preparation._record_failure(session, None, trial_id)
    request = await session.scalar(
        sa.select(DisplayProjectionJob).where(DisplayProjectionJob.trial_id == trial_id)
    )
    if request is None:
        request = DisplayProjectionJob(
            trial_id=trial_id, attempts=1, error="preparation_failed"
        )
        session.add(request)
    else:
        request.attempts = 1
        request.lease_id = None
        request.error = "preparation_failed"
    await session.commit()

    retrying_step = await client.get(
        f"/trials/{trial_id}/display",
        params={"artifact_path": "steps/step-unfinished/agent/trajectory.json"},
        headers=as_user(RUNNER),
    )
    assert (
        retrying_step.status_code == 200 and retrying_step.json()["state"] == "pending"
    )

    request.attempts = display_preparation.MAX_ATTEMPTS
    await session.commit()
    missing_step = await client.get(
        f"/trials/{trial_id}/display",
        params={"artifact_path": "steps/step-unfinished/agent/trajectory.json"},
        headers=as_user(RUNNER),
    )
    assert missing_step.status_code == 200
    assert missing_step.json()["state"] == "failed"
    assert missing_step.json()["reason"] == "preparation_failed"
    row = await session.get(
        TrialDisplayProjection, (trial_id, trial_display.DEFAULT_ARTIFACT)
    )
    assert row is not None and row.state == "ready"
    assert list(
        await session.scalars(
            sa.select(TrialDisplayChunk).where(TrialDisplayChunk.trial_id == trial_id)
        )
    )


async def test_non_purge_source_update_and_retry_preserve_saved_transcript(
    client, api_app, session, users, tmp_path
):
    """Non-purge updates and retries preserve saved root and step transcripts."""
    from ge_api.testing import as_user

    secrets = api_app.state.services.secrets
    _task_row, trial, traj, step_path, step_traj = await _seed_ready_trial(
        session, tmp_path, secrets, name="preserve-source-update"
    )
    trial_id = trial.trial_id

    # Re-preparing the same source when files are gone preserves ready copies.
    traj.unlink()
    step_traj.unlink()
    await trial_display.save_trial_display(session, trial_id, secrets)
    row = await session.get(
        TrialDisplayProjection, (trial_id, trial_display.DEFAULT_ARTIFACT)
    )
    assert row is not None and row.state == "ready"
    rev_before_source_change = row.source_revision

    # Non-purge source update keeps row/chunks and marks pending for Zero/REST parity.
    trial_row = await session.get(type(trial), trial_id, populate_existing=True)
    assert trial_row is not None
    trial_row.artifacts_digest = "sha256:" + "d" * 64
    await session.commit()
    row = await session.get(
        TrialDisplayProjection,
        (trial_id, trial_display.DEFAULT_ARTIFACT),
        populate_existing=True,
    )
    assert row is not None and row.state == "pending"
    assert row.metadata_document is not None

    # /display/retry keeps metadata_document intact on pending saved rows.
    retry_resp = await client.post(
        f"/trials/{trial_id}/display/retry", headers=as_user(RUNNER)
    )
    assert retry_resp.status_code == 200, retry_resp.text
    row = await session.get(
        TrialDisplayProjection,
        (trial_id, trial_display.DEFAULT_ARTIFACT),
        populate_existing=True,
    )
    assert row is not None and row.state == "pending"
    assert row.metadata_document is not None

    # Absent replacement restores root + step scopes to ready with honest revision.
    await trial_display.save_trial_display(session, trial_id, secrets)
    row = await session.get(
        TrialDisplayProjection,
        (trial_id, trial_display.DEFAULT_ARTIFACT),
        populate_existing=True,
    )
    assert row is not None and row.state == "ready"
    assert row.source_revision == rev_before_source_change
    step_row = await session.get(
        TrialDisplayProjection, (trial_id, step_path), populate_existing=True
    )
    assert step_row is not None and step_row.state == "ready"
    assert step_row.source_revision == rev_before_source_change
    rest_after = await client.get(
        f"/trials/{trial_id}/display", headers=as_user(RUNNER)
    )
    assert rest_after.status_code == 200 and rest_after.json()["state"] == "ready"
    chunks_after = await client.get(
        f"/trials/{trial_id}/display/chunks",
        params={"revision": rest_after.json()["revision"]},
        headers=as_user(RUNNER),
    )
    assert chunks_after.status_code == 200 and chunks_after.json()["chunks"]


async def test_record_failure_keeps_saved_chunks_and_fails_missing_step(
    client, api_app, session, users, tmp_path
):
    """Failure exhaustion restores a pending saved root while failing absent steps."""
    from ge_api.db.tables import TrialDisplayChunk
    from ge_api.services import display_preparation
    from ge_api.testing import as_user

    secrets = api_app.state.services.secrets
    _task_row, trial, _traj, _step_path, _step_traj = await _seed_ready_trial(
        session, tmp_path, secrets, name="preserve-failure-exhaustion"
    )
    trial_id = trial.trial_id
    row = await session.get(
        TrialDisplayProjection,
        (trial_id, trial_display.DEFAULT_ARTIFACT),
        populate_existing=True,
    )
    assert row is not None
    row.state = "pending"
    await session.commit()

    await display_preparation._record_failure(session, None, trial_id)
    exhausted = await session.scalar(
        sa.select(DisplayProjectionJob).where(DisplayProjectionJob.trial_id == trial_id)
    )
    if exhausted is None:
        exhausted = DisplayProjectionJob(
            trial_id=trial_id,
            attempts=display_preparation.MAX_ATTEMPTS,
            error="preparation_failed",
        )
        session.add(exhausted)
    else:
        exhausted.attempts = display_preparation.MAX_ATTEMPTS
        exhausted.lease_id = None
        exhausted.error = "preparation_failed"
    await session.commit()

    restored = await session.get(
        TrialDisplayProjection,
        (trial_id, trial_display.DEFAULT_ARTIFACT),
        populate_existing=True,
    )
    assert restored is not None and restored.state == "ready"
    preserved_missing = await client.get(
        f"/trials/{trial_id}/display",
        params={"artifact_path": "steps/step-unfinished/agent/trajectory.json"},
        headers=as_user(RUNNER),
    )
    assert preserved_missing.status_code == 200
    assert preserved_missing.json()["state"] == "failed"
    assert list(
        await session.scalars(
            sa.select(TrialDisplayChunk).where(TrialDisplayChunk.trial_id == trial_id)
        )
    )


async def test_succeeded_trial_with_null_finished_at_enqueues_on_payload_update(
    session, users, tmp_path
):
    """Updating harbor_payload on a succeeded trial with NULL finished_at enqueues."""
    task = await _task(
        session, name="null-finished-enqueue", visibility=TaskVisibility.PRIVATE
    )
    null_fin_trial = await _run(session, tmp_path, task=task)
    assert null_fin_trial.finished_at is None
    null_fin_trial.harbor_payload = {"updated_without_finished_at": True}
    await session.commit()
    assert (
        await session.scalar(
            sa.select(DisplayProjectionJob).where(
                DisplayProjectionJob.trial_id == null_fin_trial.trial_id
            )
        )
        is not None
    )


async def test_record_failure_publishes_failed_when_only_stale_version_row_exists(
    monkeypatch,
):
    """Stale projector/scrub rows do not suppress publishing a bounded failed state."""
    import sqlite3
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from sqlalchemy.dialects import sqlite

    from ge_api.services import display_preparation

    trial_id = uuid4()
    fake_trial = SimpleNamespace(
        trial_id=trial_id,
        finished_at=datetime.now(UTC),
        artifacts_digest=None,
        harbor_payload=None,
    )
    fake_job = SimpleNamespace(submitted_by=RUNNER, output_dir=None)
    monkeypatch.setattr(
        display_preparation,
        "finished_trial",
        AsyncMock(return_value=(fake_trial, fake_job)),
    )
    monkeypatch.setattr(
        display_preparation, "source_revision", lambda *_args: "src-rev"
    )

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE trial_display_projections (
            trial_id TEXT,
            artifact_path TEXT,
            revision TEXT,
            source_revision TEXT,
            projector_version INTEGER,
            scrub_version INTEGER,
            scrub_fingerprint TEXT,
            scrub_owner_id TEXT,
            scrub_generation INTEGER,
            state TEXT,
            metadata TEXT,
            chunk_count INTEGER,
            total_bytes INTEGER,
            reason TEXT,
            updated_at TEXT
        )
        """
    )
    # Seed stale projector_version and stale scrub_version saved rows.
    for artifact, proj_v, scrub_v in (
        (
            trial_display.DEFAULT_ARTIFACT,
            trial_display.PROJECTOR_VERSION - 1,
            trial_display.SCRUB_VERSION,
        ),
        (
            "steps/step-1/agent/trajectory.json",
            trial_display.PROJECTOR_VERSION,
            trial_display.SCRUB_VERSION - 1,
        ),
    ):
        conn.execute(
            """
            INSERT INTO trial_display_projections
                (trial_id, artifact_path, projector_version, scrub_version,
                 state, metadata)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (trial_id.hex, artifact, proj_v, scrub_v, "ready", '{"steps": []}'),
        )

    last_returned: list[SimpleNamespace] = []

    async def exec_scalars(stmt):
        """Evaluate _record_failure's real SELECT against the in-memory rows."""
        compiled = stmt.compile(dialect=sqlite.dialect())
        ordered = tuple(
            v.hex if hasattr(v, "hex") else v
            for k in compiled.positiontup
            for v in (compiled.params[k],)
        )
        rows = conn.execute(str(compiled), ordered).fetchall()
        result = [
            SimpleNamespace(
                state=r["state"],
                metadata_document=r["metadata"],
                reason=r["reason"],
            )
            for r in rows
        ]
        last_returned[:] = result
        return result

    added: list[object] = []
    session = SimpleNamespace(
        scalars=AsyncMock(side_effect=exec_scalars),
        execute=AsyncMock(),
        add=MagicMock(side_effect=added.append),
    )

    await display_preparation._record_failure(session, None, trial_id)
    assert session.execute.await_count == 1
    assert len(added) == 1
    assert isinstance(added[0], TrialDisplayProjection)
    assert added[0].state == "failed" and added[0].reason == "preparation_failed"
    assert added[0].projector_version == trial_display.PROJECTOR_VERSION
    assert added[0].scrub_version == trial_display.SCRUB_VERSION

    # Adding a current-version pending saved row must instead be preserved & restored.
    conn.execute(
        """
        INSERT INTO trial_display_projections
            (trial_id, artifact_path, projector_version, scrub_version,
             state, metadata, reason)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            trial_id.hex,
            "agent/root-trajectory.json",
            trial_display.PROJECTOR_VERSION,
            trial_display.SCRUB_VERSION,
            "pending",
            '{"steps": []}',
            "stale_error",
        ),
    )
    added.clear()
    session.execute.reset_mock()
    await display_preparation._record_failure(session, None, trial_id)
    assert session.execute.await_count == 0
    assert not added
    assert len(last_returned) == 1
    assert last_returned[0].state == "ready"
    assert last_returned[0].reason is None
    conn.close()


async def test_save_trial_display_scrubs_regrade_source_agent_opaque_secret(
    monkeypatch, tmp_path
):
    """Regrade display preparation masks opaque secrets from the source agent run."""
    import json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from ge_api.db.tables import JobSubmission
    from ge_api.services.job_logs import scrubber_for_materials
    from ge_api.services.trial_artifacts import ResolvedTrialArtifacts

    source_secret = "opaque_source_agent_token_12345"
    judge_secret = "opaque_regrade_judge_token_67890"
    trial_id = uuid4()
    source_job_id = uuid4()
    regrade_job_id = uuid4()

    trial_dir = tmp_path / "trial"
    (trial_dir / "agent").mkdir(parents=True)
    (trial_dir / "agent" / "trajectory.json").write_text(
        json.dumps(
            {
                "schema_version": "ATIF-v1.7",
                "agent": {"name": "codex"},
                "steps": [
                    {
                        "step_id": 1,
                        "source": "agent",
                        "message": f"source={source_secret} judge={judge_secret}",
                    }
                ],
            }
        )
    )
    resolved = ResolvedTrialArtifacts(
        trial_id=trial_id,
        trial_dir=trial_dir,
        job_dir=tmp_path,
        agent_name="codex",
    )

    source_job = SimpleNamespace(
        job_id=source_job_id,
        source_agent_job_id=None,
        submitted_by=RUNNER,
        output_dir=None,
    )
    regrade_job = SimpleNamespace(
        job_id=regrade_job_id,
        source_agent_job_id=source_job_id,
        submitted_by=RUNNER,
        output_dir=None,
    )
    fake_trial = SimpleNamespace(
        trial_id=trial_id,
        job_id=regrade_job_id,
        finished_at=datetime.now(UTC),
        artifacts_digest="sha256:" + "a" * 64,
        harbor_payload=None,
    )

    async def fake_build_scrubber(_session, _secrets, job_row):
        """Return each job's own opaque secret material."""
        if job_row.job_id == source_job_id:
            return scrubber_for_materials([source_secret])
        return scrubber_for_materials([judge_secret])

    monkeypatch.setattr(trial_display, "credential_scrubber", fake_build_scrubber)
    monkeypatch.setattr(
        trial_display,
        "finished_trial",
        AsyncMock(return_value=(fake_trial, regrade_job)),
    )
    monkeypatch.setattr(trial_display, "trial_is_finished", lambda *_args: True)
    monkeypatch.setattr(
        trial_display, "locate_trial_artifacts", AsyncMock(return_value=resolved)
    )

    inserted_chunks: list[dict] = []

    async def fake_get(model, ident, **_kwargs):
        """Return regrade/source jobs for scrubber lookup and no cached projection."""
        if model is JobSubmission:
            if ident == regrade_job_id:
                return regrade_job
            if ident == source_job_id:
                return source_job
        return None

    async def fake_scalar(stmt):
        """Return generation 1 for DisplayProjectionJob and 0 for stored_bytes."""
        sql = str(stmt)
        if "display_projection_jobs" in sql:
            return 1
        return 0

    async def fake_execute(stmt, params=None):
        """Capture inserted TrialDisplayChunk rows."""
        if "INSERT INTO trial_display_chunks" in str(stmt) and params:
            inserted_chunks.extend(params)

    session = SimpleNamespace(
        get=AsyncMock(side_effect=fake_get),
        scalar=AsyncMock(side_effect=fake_scalar),
        scalars=AsyncMock(return_value=[]),
        execute=AsyncMock(side_effect=fake_execute),
        add=MagicMock(),
        flush=AsyncMock(),
        commit=AsyncMock(),
        close=AsyncMock(),
    )

    await trial_display.save_trial_display(session, trial_id, object())
    assert inserted_chunks, "expected scrubbed chunks to be inserted"
    combined = "".join(str(chunk["content"]) for chunk in inserted_chunks)
    assert source_secret not in combined
    assert judge_secret not in combined
    assert "[redacted:credential]" in combined


async def test_save_trial_display_too_large_replaces_existing_ready_projection(
    monkeypatch, tmp_path
):
    """TooLarge during re-preparation replaces a saved ready row with display_limit."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from ge_api.services.trial_artifacts import ResolvedTrialArtifacts
    from ge_core.scrubber import Scrubber

    trial_id = uuid4()
    job_id = uuid4()
    fake_trial = SimpleNamespace(
        trial_id=trial_id,
        job_id=job_id,
        finished_at=datetime.now(UTC),
        artifacts_digest="sha256:" + "b" * 64,
        harbor_payload=None,
    )
    fake_job = SimpleNamespace(
        job_id=job_id,
        source_agent_job_id=None,
        submitted_by=RUNNER,
        output_dir=None,
    )
    existing_ready = TrialDisplayProjection(
        trial_id=trial_id,
        artifact_path=trial_display.DEFAULT_ARTIFACT,
        revision="old-rev",
        source_revision="old-src-rev",
        projector_version=trial_display.PROJECTOR_VERSION,
        scrub_version=trial_display.SCRUB_VERSION,
        scrub_fingerprint="fp",
        scrub_owner_id=RUNNER,
        scrub_generation=0,
        state="ready",
        metadata_document={"steps": []},
        chunk_count=1,
        total_bytes=42,
        reason=None,
    )
    resolved = ResolvedTrialArtifacts(
        trial_id=trial_id,
        trial_dir=tmp_path,
        job_dir=tmp_path,
        agent_name="codex",
    )

    monkeypatch.setattr(
        trial_display,
        "finished_trial",
        AsyncMock(return_value=(fake_trial, fake_job)),
    )
    monkeypatch.setattr(trial_display, "trial_is_finished", lambda *_args: True)
    monkeypatch.setattr(
        trial_display,
        "build_run_scrubber_with_fingerprint",
        AsyncMock(return_value=(Scrubber(), "fp")),
    )
    monkeypatch.setattr(
        trial_display, "locate_trial_artifacts", AsyncMock(return_value=resolved)
    )

    def raise_too_large(*_args, **_kwargs):
        """Simulate a replacement artifact exceeding display size limits."""
        raise trial_display.TooLarge("oversized replacement")

    monkeypatch.setattr(trial_display, "extract_playback", raise_too_large)

    async def fake_get(model, ident, **_kwargs):
        """Return the existing ready root projection."""
        if model is TrialDisplayProjection and ident == (
            trial_id,
            trial_display.DEFAULT_ARTIFACT,
        ):
            return existing_ready
        return None

    async def fake_scalar(stmt):
        """Return generation 1 for DisplayProjectionJob and 0 for stored_bytes."""
        sql = str(stmt)
        if "display_projection_jobs" in sql:
            return 1
        return 0

    deleted_statements: list[str] = []

    async def fake_execute(stmt, _params=None):
        """Record DELETE statements executed against trial_display_projections."""
        sql = str(stmt)
        if "DELETE FROM trial_display_projections" in sql:
            deleted_statements.append(sql)

    added: list[object] = []
    session = SimpleNamespace(
        get=AsyncMock(side_effect=fake_get),
        scalar=AsyncMock(side_effect=fake_scalar),
        scalars=AsyncMock(return_value=[]),
        execute=AsyncMock(side_effect=fake_execute),
        add=MagicMock(side_effect=added.append),
        flush=AsyncMock(),
        commit=AsyncMock(),
        close=AsyncMock(),
    )

    await trial_display.save_trial_display(session, trial_id, object())
    root_rows = [
        row
        for row in added
        if isinstance(row, TrialDisplayProjection)
        and row.artifact_path == trial_display.DEFAULT_ARTIFACT
    ]
    assert deleted_statements, "expected old ready projection to be deleted"
    assert len(root_rows) == 1
    assert root_rows[0].state == "unavailable"
    assert root_rows[0].reason == "display_limit"
    assert root_rows[0].metadata_document is None
    assert root_rows[0].chunk_count == 0
    assert root_rows[0].total_bytes == 0


async def test_every_finished_outcome_and_retry_attempt_keeps_a_saved_transcript(
    client, api_app, session, users, tmp_path
):
    """STA-115 Ruling 4: failed, cancelled, and earlier retries all keep transcripts."""
    import json
    from contextlib import asynccontextmanager
    from pathlib import Path

    from ge_api.db.tables import JobSubmission
    from ge_api.services import display_preparation
    from ge_api.testing import as_user
    from ge_core.ports.runner import RunStatus

    secrets = api_app.state.services.secrets
    task = await _task(
        session, name="all-outcomes-retries", visibility=TaskVisibility.PRIVATE
    )
    attempt0 = await _run(session, tmp_path / "a0", task=task)
    attempt0.finished_at = datetime.now(UTC)
    attempt0.exception_type = "AgentTimeoutError"
    job0 = await session.get(JobSubmission, attempt0.job_id)
    assert job0 is not None
    job0.status = RunStatus.FAILED

    attempt1 = await _run(session, tmp_path / "a1", task=task)
    attempt1.finished_at = datetime.now(UTC)
    job1 = await session.get(JobSubmission, attempt1.job_id)
    assert job1 is not None
    job1.status = RunStatus.SUCCEEDED
    job1.retry_of_trial_id = attempt0.trial_id

    cancelled = await _run(session, tmp_path / "c0", task=task)
    cancelled.finished_at = None
    job2 = await session.get(JobSubmission, cancelled.job_id)
    assert job2 is not None
    job2.status = RunStatus.CANCELLED

    for label, tr in (
        ("attempt-0-failed", attempt0),
        ("attempt-1-succeeded", attempt1),
        ("attempt-cancelled", cancelled),
    ):
        root = Path(tr.trial_uri.removeprefix("file://"))
        (root / "agent/trajectory.json").write_text(
            json.dumps(
                {
                    "schema_version": "ATIF-v1.7",
                    "agent": {"name": "codex"},
                    "steps": [
                        {"step_id": 1, "source": "agent", "message": label},
                        {"step_id": 2, "source": "agent", "message": "done"},
                    ],
                }
            )
        )
    await session.commit()

    await display_preparation.backfill_display_jobs(session, kind="trial", limit=100)
    await session.commit()

    @asynccontextmanager
    async def factory():
        """Run display preparation inside the test session."""
        yield session

    while await display_preparation.prepare_one_display(factory, object(), secrets):
        pass

    for label, tr in (
        ("attempt-0-failed", attempt0),
        ("attempt-1-succeeded", attempt1),
        ("attempt-cancelled", cancelled),
    ):
        disp = await client.get(
            f"/trials/{tr.trial_id}/display", headers=as_user(RUNNER)
        )
        assert disp.status_code == 200 and disp.json()["state"] == "ready", (
            label,
            disp.text,
        )
        chunks = await client.get(
            f"/trials/{tr.trial_id}/display/chunks",
            params={"revision": disp.json()["revision"]},
            headers=as_user(RUNNER),
        )
        assert chunks.status_code == 200 and label in chunks.text, (label, chunks.text)
