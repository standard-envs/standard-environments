"""Saved workflow manifests expose their destination folder."""

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID

from ge_worker.run_save import _SavedSession, _Seen, _summary


def test_summary_names_the_saved_run_folder() -> None:
    """A reader can reproduce the stored lane and folder on its own disk."""
    now = datetime(2026, 12, 22, tzinfo=UTC)
    run = SimpleNamespace(
        workflow="made-up workflow",
        lane="review",
        folder="2026-12-22-120000-12345678",
        name="made-up run",
        started_at=now,
        ended_at=now,
    )
    session = SimpleNamespace(
        session_id=UUID(int=1),
        cli_session_id="made-up-session",
        cli="codex",
        seat="reviewer",
        model_name=None,
        parent_cli_session_id=None,
        step_count=1,
        last_batch=1,
    )
    saved = _SavedSession(
        session=session, atif="atif/codex/session.json", sha256="a" * 64, steps=1
    )
    raw = _summary(_Seen(run=run, sessions=[session]), UUID(int=2), [saved], [])
    assert raw is not None
    result = json.loads(raw)
    assert result.get("folder") == "2026-12-22-120000-12345678"
    assert result["lane"] == "review"
