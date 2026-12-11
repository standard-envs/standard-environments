"""Tests for symlink- and FIFO-safe retained agent metadata and ingest reads."""

from __future__ import annotations

import json
import os
import signal
from pathlib import Path

import pytest

from ge_api.services import retained_agent_metadata as retained_readers
from ge_api.services.results import (
    _collect_reward_details,
    _read_lock_digest,
    _read_trial_results,
)
from ge_api.services.retained_agent_metadata import (
    _atif_document,
    _atif_documents,
    _steps_without_agent,
    collect_retained_agent_metadata,
    collect_retained_agent_metrics,
)
from ge_cli_core.harbor.safe_read import open_confined_text


class _HangTimeout(BaseException):
    """Non-OSError timeout so ``except OSError:`` cannot swallow a FIFO hang."""


def _with_alarm(seconds: int, message: str, fn):
    """Run *fn* under SIGALRM so a blocking FIFO open fails fast."""

    def _handler(_signum, _frame):
        """Raise ``_HangTimeout`` when SIGALRM fires."""
        raise _HangTimeout(message)

    old = signal.signal(signal.SIGALRM, _handler)
    signal.alarm(seconds)
    try:
        return fn()
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


def test_retained_agent_metadata_refuses_symlinks_and_fifos(tmp_path: Path) -> None:
    """Retained agent readers refuse symlinks and FIFOs without hanging."""
    if os.name != "posix":
        pytest.skip("POSIX symlink/FIFO test")

    outside = tmp_path / "outside"
    outside.mkdir()
    secret_atif = outside / "trajectory.json"
    secret_atif.write_text(
        json.dumps({"agent": {"model_name": "LEAKED_RETAINED_MODEL"}, "steps": []}),
        encoding="utf-8",
    )
    secret_result = outside / "result.json"
    secret_result.write_text(
        json.dumps(
            {
                "step_results": [
                    {
                        "step_name": "leaked_step",
                        "agent_execution": None,
                        "agent_result": None,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    secret_session = outside / "s.jsonl"
    secret_session.write_text('{"type":"session_meta"}\n', encoding="utf-8")

    agent1 = tmp_path / "t1" / "agent"
    agent1.mkdir(parents=True)
    (agent1 / "trajectory.json").symlink_to(secret_atif)
    assert _atif_document(agent1) is None
    assert list(_atif_documents([agent1])) == [None]

    agent2 = tmp_path / "t2" / "agent"
    agent2.mkdir(parents=True)
    os.mkfifo(agent2 / "trajectory.json")
    assert (
        _with_alarm(2, "_atif_document hung on FIFO", lambda: _atif_document(agent2))
        is None
    )

    trial3 = tmp_path / "t3"
    trial3.mkdir()
    (trial3 / "result.json").symlink_to(secret_result)
    assert _steps_without_agent(trial3) == set()

    sess_link = agent1 / "s.jsonl"
    sess_link.symlink_to(secret_session)
    with pytest.raises(OSError), open_confined_text(sess_link, root=agent1):
        pass

    sess_fifo = agent1 / "pipe.jsonl"
    os.mkfifo(sess_fifo)

    def _open_fifo() -> None:
        """Assert opening a FIFO retained session raises OSError."""
        with pytest.raises(OSError), open_confined_text(sess_fifo, root=agent1):
            pass

    _with_alarm(2, "open_confined_text hung on FIFO", _open_fifo)


def test_collect_retained_agent_metadata_ignores_linked_session_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A symlinked Codex session file adds no effort or token metrics."""
    if os.name != "posix":
        pytest.skip("POSIX symlink test")

    outside = tmp_path / "outside"
    outside.mkdir()
    secret_session = outside / "leaked.jsonl"
    usage = {"input_tokens": 120, "cached_input_tokens": 0, "output_tokens": 30}
    lines = [
        {"type": "session_meta", "payload": {"id": "s-leak"}},
        {"type": "turn_context", "payload": {"effort": "high"}},
        {
            "type": "event_msg",
            "payload": {"type": "token_count", "info": {"total_token_usage": usage}},
        },
    ]
    secret_session.write_text(
        "\n".join(json.dumps(row) for row in lines) + "\n", encoding="utf-8"
    )

    trial = tmp_path / "trial_sess"
    sessions = trial / "agent" / "sessions"
    sessions.mkdir(parents=True)
    (trial / "agent" / "trajectory.json").write_text(
        json.dumps({"agent": {"name": "codex", "model_name": "m"}, "steps": []}),
        encoding="utf-8",
    )
    sess_link = sessions / "leaked.jsonl"
    sess_link.symlink_to(secret_session)

    # Normal discovery skips the linked session file; even if a link reaches
    # _session_metrics, open_confined_text refuses it so nothing leaks.
    assert collect_retained_agent_metadata(trial) == (None, ())
    monkeypatch.setattr(
        retained_readers,
        "_retained_session_paths",
        lambda _agent_dir, _budget: iter([sess_link]),
    )
    assert collect_retained_agent_metadata(trial) == (None, ())


def test_symlinked_step_keeps_coverage_incomplete_and_does_not_fallback(
    tmp_path: Path,
) -> None:
    """A symlinked step agent leaves totals incomplete and never falls back to root."""
    if os.name != "posix":
        pytest.skip("POSIX symlink test")

    outside = tmp_path / "outside"
    outside.mkdir()
    valid_atif = json.dumps(
        {
            "agent": {"name": "codex", "model_name": "m"},
            "final_metrics": {
                "total_prompt_tokens": 100,
                "total_completion_tokens": 25,
                "total_cached_tokens": 0,
            },
            "steps": [],
        }
    )
    (outside / "trajectory.json").write_text(valid_atif, encoding="utf-8")

    # Step a is regular, step b/agent is symlinked: total_prompt_tokens must NOT
    # be reported as complete (100) while step b is unreadable.
    trial1 = tmp_path / "trial1"
    (trial1 / "steps" / "a" / "agent").mkdir(parents=True)
    (trial1 / "steps" / "a" / "agent" / "trajectory.json").write_text(
        valid_atif, encoding="utf-8"
    )
    (trial1 / "steps" / "b").mkdir(parents=True)
    (trial1 / "steps" / "b" / "agent").symlink_to(outside)

    summary1 = collect_retained_agent_metrics(trial1)
    assert summary1 is not None
    assert len(summary1["trajectories"]) == 2
    assert summary1.get("total_prompt_tokens") is None

    # Every step symlinked must NOT fall back to root agent/trajectory.json.
    trial2 = tmp_path / "trial2"
    (trial2 / "agent").mkdir(parents=True)
    (trial2 / "agent" / "trajectory.json").write_text(valid_atif, encoding="utf-8")
    (trial2 / "steps").mkdir(parents=True)
    (trial2 / "steps" / "only").symlink_to(outside)

    summary2 = collect_retained_agent_metrics(trial2)
    assert summary2 is not None
    assert summary2.get("total_prompt_tokens") is None

    # A symlinked trial directory itself (with real steps/s1/agent beneath it)
    # must be refused by both _agent_directories and _atif_document.
    outside_trial = tmp_path / "outside_retained_trial"
    (outside_trial / "steps" / "s1" / "agent").mkdir(parents=True)
    (outside_trial / "steps" / "s1" / "agent" / "trajectory.json").write_text(
        valid_atif, encoding="utf-8"
    )
    linked_trial = tmp_path / "trial_link"
    linked_trial.symlink_to(outside_trial)
    assert collect_retained_agent_metrics(linked_trial) is None
    assert _atif_document(linked_trial / "steps" / "s1" / "agent") is None


def test_results_ingest_helpers_refuse_symlinks(tmp_path: Path) -> None:
    """Ingest helpers refuse symlinked verifier dirs and lock.json files."""
    if os.name != "posix":
        pytest.skip("POSIX symlink test")

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "reward-details.json").write_text(
        json.dumps({"reward": {"score": 1.0}}), encoding="utf-8"
    )
    secret_lock = outside / "lock.json"
    secret_lock.write_text(
        json.dumps({"task": {"digest": "sha256:" + ("a" * 64)}}), encoding="utf-8"
    )

    trial = tmp_path / "trial"
    trial.mkdir()
    (trial / "verifier").symlink_to(outside)
    (trial / "lock.json").symlink_to(secret_lock)

    assert _collect_reward_details(trial) == {}
    assert _read_lock_digest(trial / "lock.json") is None

    # Ingestion refuses a symlinked per-trial directory pointing outside the job root.
    outside_trial = tmp_path / "outside_trial"
    outside_trial.mkdir()
    (outside_trial / "result.json").write_text(
        json.dumps(
            {
                "id": "leaked-trial",
                "task_name": "task-a",
                "trial_name": "task-a__leaked",
                "agent_info": {"name": "codex", "model_info": {"name": "m"}},
                "verifier_result": {"rewards": {"reward": 1.0}},
            }
        ),
        encoding="utf-8",
    )
    job_root = tmp_path / "job_root"
    job_root.mkdir()
    (job_root / "task-a__leaked").symlink_to(outside_trial)

    ingested = _read_trial_results(job_root)
    assert ingested.candidates == []
    assert ingested.unreadable == 1

    # An operator-linked job folder itself still ingests normally.
    real_job = tmp_path / "real_job_ok"
    (real_job / "task-a__good").mkdir(parents=True)
    (real_job / "task-a__good" / "result.json").write_text(
        json.dumps(
            {
                "id": "good-trial",
                "task_name": "task-a",
                "trial_name": "task-a__good",
                "agent_info": {"name": "codex", "model_info": {"name": "m"}},
                "verifier_result": {"rewards": {"reward": 1.0}},
            }
        ),
        encoding="utf-8",
    )
    linked_job = tmp_path / "latest_job"
    linked_job.symlink_to(real_job)
    ok_ingested = _read_trial_results(linked_job)
    assert len(ok_ingested.candidates) == 1
    assert ok_ingested.unreadable == 0
