"""Prepared displays preserve large steps and authorize every bounded hot read."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from test_trial_artifacts_api import RUNNER, STRANGER, _run, _task

from ge_api.db.tables import (
    DisplayProjectionJob,
    JobSubmission,
    TaskDisplayProjection,
    TrialDisplayChunk,
    TrialDisplayProjection,
)
from ge_api.services import trial_display
from ge_api.services.bundles import ingest_bundle
from ge_api.services.task_workspace import read_task_workspace
from ge_api.testing import as_user, write_bundle
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.scrubber import Scrubber


def test_step_chunks_preserve_large_unicode_and_scrub_before_splitting():
    """Huge steps stay complete and a secret crossing the byte cap cannot leak."""
    secret = "opaque-secret-material"
    document = {
        "schema_version": "ATIF-v1.7",
        "agent": {"name": "any-harness"},
        "extra": {"retained": True},
        "steps": [
            {
                "step_id": 1,
                "source": "agent",
                "message": "界" * 50000 + secret + "😀" * 50000,
            },
            {
                "step_id": 2,
                "source": "tool",
                "observation": {"results": [{"content": secret}]},
            },
        ],
    }
    metadata, chunks, total = trial_display.playback_chunks(
        document, Scrubber([secret])
    )
    assert metadata == {
        "schema_version": "ATIF-v1.7",
        "agent": {"name": "any-harness"},
        "extra": {"retained": True},
        "step_count": 2,
    }
    assert len(chunks) > 2
    assert all(
        len(row["content"].encode()) <= trial_display.CHUNK_BYTES for row in chunks
    )
    assert total == sum(len(row["content"].encode()) for row in chunks)
    restored = [
        json.loads(
            "".join(row["content"] for row in chunks if row["step_index"] == index)
        )
        for index in range(2)
    ]
    assert "界" * 50000 in restored[0]["message"]
    assert "😀" * 50000 in restored[0]["message"]
    assert secret not in json.dumps(restored)
    assert restored[1]["step_id"] == 2
    from ge_core.scrubber import scrub_structure

    assert {
        **{key: value for key, value in metadata.items() if key != "step_count"},
        "steps": restored,
    } == scrub_structure(document, Scrubber([secret]))
    assert [row["chunk_index"] for row in chunks] == list(range(len(chunks)))






def test_the_synced_display_query_reads_the_current_scrub_version():
    """Zero's trial display query names the same scrub version the API stamps, so the
    synced read never serves a projection the REST read withholds."""
    queries = Path(__file__).parents[2] / "zero" / "src" / "queries.ts"
    text = queries.read_text()
    wheres = re.findall(r"where\('scrubVersion', (\d+)\)", text)
    assert wheres == [str(trial_display.SCRUB_VERSION)]
    projectors = re.findall(r"trialDisplay.*?where\('projectorVersion', (\d+)\)", text)
    assert projectors == [str(trial_display.PROJECTOR_VERSION)]
    assert "trialDisplay.where('state', 'ready')" in text






















@pytest.mark.parametrize("limit", ["bytes", "chunks"])
def test_playback_refuses_aggregate_limits_without_partial_content(monkeypatch, limit):
    """Many small steps cannot bypass either prepared playback bound."""
    from ge_core.storage_stream import TooLarge

    document = {"steps": [{"message": "x" * 32} for _ in range(4)]}
    if limit == "bytes":
        monkeypatch.setattr(trial_display, "MAX_PLAYBACK_BYTES", 100, raising=False)
    else:
        monkeypatch.setattr(trial_display, "MAX_PLAYBACK_CHUNKS", 3, raising=False)
    with pytest.raises(TooLarge):
        trial_display.playback_chunks(document, Scrubber())


def test_playback_checks_source_size_before_scrubbing(monkeypatch):
    """A refused large document never creates a full scrubbed copy."""
    from ge_core.storage_stream import TooLarge

    monkeypatch.setattr(trial_display, "MAX_PLAYBACK_BYTES", 32, raising=False)

    def no_scrub(value):
        """The source limit is checked before the scrubber sees any content."""
        raise AssertionError("oversized display was scrubbed")

    with pytest.raises(TooLarge):
        trial_display.playback_chunks({"steps": [{"message": "x" * 64}]}, no_scrub)


def test_native_prepared_source_limit_precedes_fold(tmp_path, monkeypatch):
    """Prepared playback refuses a large native transcript before parsing it."""
    from ge_api.services import trial_artifacts
    from ge_core.storage_stream import TooLarge

    agent = tmp_path / "agent"
    agent.mkdir()
    (agent / "codex.txt").write_text("x" * 64)
    monkeypatch.setattr(trial_artifacts, "projection_eligible", lambda name: True)
    monkeypatch.setattr(trial_artifacts, "agent_log_name", lambda name: "codex.txt")
    monkeypatch.setattr(
        trial_artifacts, "incremental_projector_for", lambda name: object()
    )

    def no_fold(*args, **kwargs):
        """The bounded source must be refused before any native fold work."""
        raise AssertionError("oversized native source was folded")

    monkeypatch.setattr(trial_artifacts, "_single_agent_step_trajectory", no_fold)
    with pytest.raises(TooLarge):
        trial_artifacts.read_single_step_transcript_source(
            tmp_path, "codex", max_bytes=32
        )






@pytest.mark.parametrize("value", ["\n\t\x00界😀", {1: [True, None, 3.5]}, {}])
def test_display_size_matches_compact_json(value):
    """The bounded counter counts escapes, Unicode and JSON keys exactly."""
    from ge_api.services.display_limits import bounded_json_size

    assert bounded_json_size(value, 1000) == len(
        json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )


def test_prepared_sealed_source_limit_precedes_read(tmp_path, monkeypatch):
    """A large retained ATIF file is refused before loading its payload."""
    from uuid import uuid4

    from ge_api.services import trial_artifacts
    from ge_core.storage_stream import TooLarge

    agent = tmp_path / "agent"
    agent.mkdir()
    (agent / "trajectory.json").write_text("x" * 64)
    monkeypatch.setattr(trial_display, "MAX_PLAYBACK_BYTES", 32)

    def no_read(*args, **kwargs):
        """The prepared source budget is enforced before reading the file."""
        raise AssertionError("oversized sealed source was read")

    monkeypatch.setattr(trial_artifacts._LocalFile, "read_exact", no_read)
    resolved = trial_artifacts.ResolvedTrialArtifacts(
        uuid4(), tmp_path, tmp_path, "codex"
    )
    with pytest.raises(TooLarge):
        trial_display.extract_playback(
            resolved, trial_display.DEFAULT_ARTIFACT, Scrubber()
        )


def test_prepared_native_fold_enforces_encoded_result_limit(tmp_path, monkeypatch):
    """A small native source cannot expand past the prepared fold's byte budget."""
    from types import SimpleNamespace

    from ge_api.services import trial_artifacts
    from ge_core.storage_stream import TooLarge

    agent = tmp_path / "agent"
    agent.mkdir()
    (agent / "codex.txt").write_text("line\n")
    monkeypatch.setattr(trial_artifacts, "projection_eligible", lambda name: True)
    monkeypatch.setattr(trial_artifacts, "agent_log_name", lambda name: "codex.txt")
    projector = SimpleNamespace(
        feed=lambda *args, **kwargs: SimpleNamespace(steps=[{"message": "x" * 128}])
    )
    monkeypatch.setattr(
        trial_artifacts, "incremental_projector_for", lambda name: projector
    )
    monkeypatch.setattr(
        trial_artifacts, "_single_agent_step_trajectory", lambda *args, **kwargs: {}
    )
    with pytest.raises(TooLarge):
        trial_artifacts.read_single_step_transcript_source(
            tmp_path, "codex", max_bytes=64
        )
