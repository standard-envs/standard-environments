"""Fast unit tests for display preparation failure recovery, scrubbing, and limits."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

from sqlalchemy.dialects import sqlite

from ge_api.db.tables import (
    DisplayProjectionJob,
    JobSubmission,
    TrialDisplayProjection,
)
from ge_api.services import display_preparation, trial_display
from ge_api.services.job_logs import scrubber_for_materials
from ge_api.services.trial_artifacts import ResolvedTrialArtifacts
from ge_cli_core.scrubber import Scrubber
from ge_core.ports.identity import Principal, Role

RUNNER = "user_runner"


async def test_record_failure_keeps_saved_chunks_and_fails_missing_step(monkeypatch):
    """Failure exhaustion restores a pending saved root while failing absent steps."""
    trial_id = uuid4()
    fake_trial = SimpleNamespace(
        agent_name="codex",
        trial_id=trial_id,
        finished_at=datetime.now(UTC),
        artifacts_digest="sha256:" + "d" * 64,
        harbor_payload=None,
    )
    fake_job = SimpleNamespace(submitted_by=RUNNER, output_dir=None)
    saved_root = TrialDisplayProjection(
        trial_id=trial_id,
        artifact_path=trial_display.DEFAULT_ARTIFACT,
        revision="saved-rev",
        source_revision="old-src-rev",
        projector_version=trial_display.PROJECTOR_VERSION,
        scrub_version=trial_display.SCRUB_VERSION,
        scrub_fingerprint="fp",
        scrub_owner_id=RUNNER,
        scrub_generation=0,
        state="pending",
        metadata_document={"steps": []},
        chunk_count=1,
        total_bytes=42,
        reason="stale_error",
    )
    exhausted_job = DisplayProjectionJob(
        trial_id=trial_id,
        attempts=display_preparation.MAX_ATTEMPTS,
        lease_id=None,
        error="preparation_failed",
    )

    monkeypatch.setattr(
        display_preparation,
        "finished_trial",
        AsyncMock(return_value=(fake_trial, fake_job)),
    )
    monkeypatch.setattr(
        trial_display,
        "authorized_trial",
        AsyncMock(return_value=(fake_trial, fake_job)),
    )

    added: list[object] = []

    async def fake_get(model, ident, **_kwargs):
        """Return the restored saved root projection for read_display."""
        if model is TrialDisplayProjection and ident == (
            trial_id,
            trial_display.DEFAULT_ARTIFACT,
        ):
            return saved_root
        return None

    async def fake_scalar(stmt):
        """Return None for the absent step and the exhausted queue row."""
        if "display_projection_jobs" in str(stmt):
            return exhausted_job
        return None

    session = SimpleNamespace(
        scalars=AsyncMock(return_value=[saved_root]),
        execute=AsyncMock(),
        add=MagicMock(side_effect=added.append),
        get=AsyncMock(side_effect=fake_get),
        scalar=AsyncMock(side_effect=fake_scalar),
    )

    await display_preparation._record_failure(session, None, trial_id)
    assert saved_root.state == "ready"
    assert saved_root.reason is None
    assert session.execute.await_count == 0
    assert not added

    missing_step = await trial_display.read_display(
        session,
        Principal(user_id=RUNNER, role=Role.CONTRIBUTOR),
        trial_id,
        "steps/step-unfinished/agent/trajectory.json",
    )
    assert missing_step is not None
    assert missing_step["state"] == "failed"
    assert missing_step["reason"] == "preparation_failed"


async def test_record_failure_publishes_failed_when_only_stale_version_row_exists(
    monkeypatch,
):
    """Stale projector/scrub rows do not suppress publishing a bounded failed state."""
    trial_id = uuid4()
    fake_trial = SimpleNamespace(
        agent_name="codex",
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
        display_preparation, "source_revision", lambda *_args, **_kwargs: "src-rev"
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
        scalar=AsyncMock(return_value=False),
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
        agent_name="codex",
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
        """Capture inserted TrialDisplayChunk rows; the trial has no team seats."""
        if "INSERT INTO trial_display_chunks" in str(stmt) and params:
            inserted_chunks.extend(params)
        return []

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
    trial_id = uuid4()
    job_id = uuid4()
    fake_trial = SimpleNamespace(
        agent_name="codex",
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

    deleted_targets: list[tuple[object, object]] = []

    async def fake_execute(stmt, _params=None):
        """Record bound (trial_id, artifact_path) pairs deleted from projections."""
        sql = str(stmt)
        if "DELETE FROM trial_display_projections" in sql:
            params = stmt.compile().params
            deleted_targets.append(
                (params.get("trial_id_1"), params.get("artifact_path_1"))
            )
        return []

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
    assert (trial_id, trial_display.DEFAULT_ARTIFACT) in deleted_targets, (
        "expected seeded ready root projection to be deleted"
    )
    assert len(root_rows) == 1
    assert root_rows[0].state == "unavailable"
    assert root_rows[0].reason == "display_limit"
    assert root_rows[0].metadata_document is None
    assert root_rows[0].chunk_count == 0
    assert root_rows[0].total_bytes == 0


async def test_save_trial_display_reads_agent_tree_when_refused_regrade_has_none(
    monkeypatch, tmp_path
):
    """A grader that refused before copying the agent's files leaves no transcript in
    its own tree; the saved transcript comes from the agent phase's tree instead."""
    trial_id = uuid4()
    job_id = uuid4()
    grader_dir = tmp_path / "grader-trial"
    grader_dir.mkdir()
    agent_dir = tmp_path / "agent-trial"
    (agent_dir / "agent").mkdir(parents=True)
    (agent_dir / "agent" / "trajectory.json").write_text(
        json.dumps(
            {
                "schema_version": "ATIF-v1.7",
                "agent": {"name": "codex"},
                "steps": [{"step_id": 1, "source": "agent", "message": "final answer"}],
            }
        )
    )
    trees = {
        None: ResolvedTrialArtifacts(
            trial_id=trial_id,
            trial_dir=grader_dir,
            job_dir=tmp_path,
            agent_name="codex",
        ),
        "agent": ResolvedTrialArtifacts(
            trial_id=trial_id, trial_dir=agent_dir, job_dir=tmp_path, agent_name="codex"
        ),
    }
    fake_trial = SimpleNamespace(
        agent_name="codex",
        trial_id=trial_id,
        job_id=job_id,
        finished_at=datetime.now(UTC),
        artifacts_digest=None,
        harbor_payload=None,
    )
    fake_job = SimpleNamespace(
        job_id=job_id, source_agent_job_id=None, submitted_by=RUNNER, output_dir=None
    )

    async def fake_locate(_session, _trial, *, phase=None, **_kwargs):
        """The grader tree by default, the agent phase's tree when asked for it."""
        return trees[phase]

    monkeypatch.setattr(
        trial_display, "finished_trial", AsyncMock(return_value=(fake_trial, fake_job))
    )
    monkeypatch.setattr(trial_display, "trial_is_finished", lambda *_args: True)
    monkeypatch.setattr(
        trial_display,
        "build_run_scrubber_with_fingerprint",
        AsyncMock(return_value=(Scrubber(), "fp")),
    )
    monkeypatch.setattr(trial_display, "locate_trial_artifacts", fake_locate)

    inserted_chunks: list[dict] = []

    async def fake_scalar(stmt):
        """Return generation 1 for DisplayProjectionJob and 0 for stored_bytes."""
        return 1 if "display_projection_jobs" in str(stmt) else 0

    async def fake_execute(stmt, params=None):
        """Capture inserted TrialDisplayChunk rows; the trial has no team seats."""
        if "INSERT INTO trial_display_chunks" in str(stmt) and params:
            inserted_chunks.extend(params)
        return []

    added: list[object] = []
    session = SimpleNamespace(
        get=AsyncMock(return_value=None),
        scalar=AsyncMock(side_effect=fake_scalar),
        scalars=AsyncMock(return_value=[]),
        execute=AsyncMock(side_effect=fake_execute),
        add=MagicMock(side_effect=added.append),
        flush=AsyncMock(),
        commit=AsyncMock(),
        close=AsyncMock(),
    )

    await trial_display.save_trial_display(session, trial_id, object())
    root = [
        row
        for row in added
        if isinstance(row, TrialDisplayProjection)
        and row.artifact_path == trial_display.DEFAULT_ARTIFACT
    ]
    assert [row.state for row in root] == ["ready"]
    assert "final answer" in "".join(str(chunk["content"]) for chunk in inserted_chunks)
