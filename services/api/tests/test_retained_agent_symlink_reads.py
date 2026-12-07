"""Red-first tests for symlink- and FIFO-safe retained agent metadata reads (PR B)."""

from __future__ import annotations

import json
import os
import signal
from pathlib import Path

import pytest

from ge_api.services.retained_agent_metadata import (
    _atif_document,
    _atif_documents,
    _open_retained_session,
    _steps_without_agent,
)


class _HangTimeout(BaseException):
    """Non-OSError timeout so ``except OSError:`` cannot swallow a FIFO hang."""


def _with_alarm(seconds: int, message: str, fn):
    def _handler(_signum, _frame):
        raise _HangTimeout(message)

    old = signal.signal(signal.SIGALRM, _handler)
    signal.alarm(seconds)
    try:
        return fn()
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


def test_retained_agent_metadata_refuses_symlinks_and_fifos(tmp_path: Path) -> None:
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

    # _atif_document / _atif_documents refuse leaf symlink & FIFO
    agent1 = tmp_path / "t1" / "agent"
    agent1.mkdir(parents=True)
    (agent1 / "trajectory.json").symlink_to(secret_atif)
    assert _atif_document(agent1) is None
    assert list(_atif_documents([agent1])) == [None]

    # _atif_document refuses FIFO without hanging
    agent2 = tmp_path / "t2" / "agent"
    agent2.mkdir(parents=True)
    os.mkfifo(agent2 / "trajectory.json")
    assert (
        _with_alarm(2, "_atif_document hung on FIFO", lambda: _atif_document(agent2))
        is None
    )

    # _steps_without_agent refuses symlinked result.json
    trial3 = tmp_path / "t3"
    trial3.mkdir()
    (trial3 / "result.json").symlink_to(secret_result)
    assert _steps_without_agent(trial3) == set()

    # _open_retained_session still refuses leaf symlink & FIFO (via shared helper)
    sess_link = agent1 / "s.jsonl"
    sess_link.symlink_to(secret_session)
    with pytest.raises(OSError), _open_retained_session(sess_link):
        pass

    sess_fifo = agent1 / "pipe.jsonl"
    os.mkfifo(sess_fifo)

    def _open_fifo() -> None:
        with pytest.raises(OSError), _open_retained_session(sess_fifo):
            pass

    _with_alarm(2, "_open_retained_session hung on FIFO", _open_fifo)
