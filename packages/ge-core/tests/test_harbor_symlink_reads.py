"""Tests for symlink-, socket-, and FIFO-safe GE Harbor readers (PR B)."""

from __future__ import annotations

import errno
import json
import os
import signal
import socket
import tempfile
from pathlib import Path

import pytest

from ge_core.gcp_batch.usage import verifier_timeouts
from ge_core.harbor import batch_evidence
from ge_core.harbor.attempt_outcome import (
    collect_agent_final_message,
    collect_agent_model_call_evidence,
    collect_verifier_stdout,
)
from ge_core.harbor.regrade_policy import collection_failed
from ge_core.harbor.reward_errors import (
    INVALID_REWARD_DIMENSION,
    InvalidRewardErrors,
    collect_reward_errors,
    read_reward_errors,
)
from ge_core.harbor.safe_read import (
    ConfinedReadRefusedError,
    open_confined_bytes,
    read_confined_bytes,
    read_confined_text,
)
from ge_core.harbor.verifier_details import (
    VERIFIER_DETAIL_FORMATS,
    InvalidVerifierDetails,
    collect_verifier_details,
)


def _outside(tmp_path: Path, name: str, content: str) -> tuple[Path, Path]:
    """Create a host file outside the trial directory."""
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir(exist_ok=True)
    secret = outside_dir / name
    secret.write_text(content, encoding="utf-8")
    return outside_dir, secret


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


def test_attempt_outcome_readers_refuse_symlinks_parent_links_and_fifos(
    tmp_path: Path,
) -> None:
    """Attempt-outcome readers return None on links, linked parents, and FIFOs."""
    if os.name != "posix":
        pytest.skip("POSIX symlink/FIFO test")

    outside_dir, secret_stdout = _outside(
        tmp_path, "stdout.txt", "[verifier] NOT SCORED: LEAKED_HOST_STDOUT\n"
    )
    _, secret_atif = _outside(
        tmp_path,
        "atif.json",
        json.dumps(
            {
                "steps": [
                    {
                        "source": "agent",
                        "model_name": "leaked-host-model",
                        "message": "LEAKED_HOST_ATIF",
                    }
                ]
            }
        ),
    )

    t1 = tmp_path / "t1"
    (t1 / "verifier").mkdir(parents=True)
    (t1 / "agent").mkdir(parents=True)
    (t1 / "verifier" / "test-stdout.txt").symlink_to(secret_stdout)
    (t1 / "agent" / "trajectory.json").symlink_to(secret_atif)

    assert collect_verifier_stdout(t1) is None
    assert collect_agent_final_message(t1) is None
    assert collect_agent_model_call_evidence(t1) == (None, None)

    t2 = tmp_path / "t2"
    t2.mkdir()
    (outside_dir / "test-stdout.txt").write_text("LEAKED_PARENT_STDOUT\n")
    (outside_dir / "trajectory.json").write_text(secret_atif.read_text())
    (t2 / "verifier").symlink_to(outside_dir)
    (t2 / "agent").symlink_to(outside_dir)

    assert collect_verifier_stdout(t2) is None
    assert collect_agent_final_message(t2) is None
    assert collect_agent_model_call_evidence(t2) == (None, None)

    t3 = tmp_path / "t3"
    (t3 / "verifier").mkdir(parents=True)
    (t3 / "agent").mkdir(parents=True)
    os.mkfifo(t3 / "verifier" / "test-stdout.txt")
    os.mkfifo(t3 / "agent" / "trajectory.json")

    assert (
        _with_alarm(
            2,
            "collect_verifier_stdout hung on FIFO",
            lambda: collect_verifier_stdout(t3),
        )
        is None
    )
    assert (
        _with_alarm(
            2,
            "collect_agent_final_message hung on FIFO",
            lambda: collect_agent_final_message(t3),
        )
        is None
    )
    assert _with_alarm(
        2,
        "collect_agent_model_call_evidence hung on FIFO",
        lambda: collect_agent_model_call_evidence(t3),
    ) == (None, None)


def test_reward_errors_refuses_symlinks_dangling_links_and_fifos_with_named_error(
    tmp_path: Path,
) -> None:
    """Reward-error sidecar links and FIFOs raise InvalidRewardErrors."""
    if os.name != "posix":
        pytest.skip("POSIX symlink/FIFO test")

    _, secret = _outside(
        tmp_path,
        "errors.json",
        json.dumps({"reward": {"status": "errored", "error": "LEAKED_HOST_ERR"}}),
    )

    t1 = tmp_path / "t1"
    (t1 / "verifier").mkdir(parents=True)
    (t1 / "verifier" / "reward-errors.json").symlink_to(secret)
    with pytest.raises(InvalidRewardErrors):
        read_reward_errors(t1 / "verifier" / "reward-errors.json")
    assert INVALID_REWARD_DIMENSION in collect_reward_errors(t1)

    t2 = tmp_path / "t2"
    (t2 / "verifier").mkdir(parents=True)
    (t2 / "verifier" / "reward-errors.json").symlink_to(tmp_path / "missing.json")
    with pytest.raises(InvalidRewardErrors):
        read_reward_errors(t2 / "verifier" / "reward-errors.json")
    assert INVALID_REWARD_DIMENSION in collect_reward_errors(t2)

    t3 = tmp_path / "t3"
    (t3 / "verifier").mkdir(parents=True)
    os.mkfifo(t3 / "verifier" / "reward-errors.json")

    def _read_fifo() -> None:
        """Assert reading a FIFO sidecar raises InvalidRewardErrors."""
        with pytest.raises(InvalidRewardErrors):
            read_reward_errors(t3 / "verifier" / "reward-errors.json")

    _with_alarm(2, "read_reward_errors hung on FIFO", _read_fifo)


def test_verifier_details_refuses_symlinks_linked_dirs_dangling_and_fifos(
    tmp_path: Path,
) -> None:
    """Verifier details refuse links, symlinked verifier dirs, dangling links, FIFOs."""
    if os.name != "posix":
        pytest.skip("POSIX symlink/FIFO test")

    filename = VERIFIER_DETAIL_FORMATS[0].filename
    outside_dir, secret = _outside(
        tmp_path, filename, json.dumps({"reward": {"score": 1.0}})
    )

    v1 = tmp_path / "v1"
    v1.mkdir()
    (v1 / filename).symlink_to(secret)
    with pytest.raises(InvalidVerifierDetails):
        collect_verifier_details(v1, task_dir=None)

    v2 = tmp_path / "v2"
    v2.mkdir()
    (v2 / filename).symlink_to(tmp_path / "does-not-exist.json")
    with pytest.raises(InvalidVerifierDetails):
        collect_verifier_details(v2, task_dir=None)

    v3 = tmp_path / "v3"
    v3.mkdir()
    os.mkfifo(v3 / filename)

    def _read_fifo() -> None:
        """Assert reading a FIFO details file raises InvalidVerifierDetails."""
        with pytest.raises(InvalidVerifierDetails):
            collect_verifier_details(v3, task_dir=None)

    _with_alarm(2, "collect_verifier_details hung on FIFO", _read_fifo)

    # Symlinked verifier/ directory itself must also raise InvalidVerifierDetails.
    t4 = tmp_path / "t4"
    t4.mkdir()
    (t4 / "verifier").symlink_to(outside_dir)
    with pytest.raises(InvalidVerifierDetails):
        collect_verifier_details(t4 / "verifier", task_dir=None)
    with pytest.raises(InvalidVerifierDetails):
        collect_verifier_details(t4 / "verifier", task_dir=None, root=t4)


def test_regrade_policy_collection_failed_refuses_symlink_and_fifo_manifest(
    tmp_path: Path,
) -> None:
    """Regrade manifest checks fail closed on links, linked parents, and FIFOs."""
    if os.name != "posix":
        pytest.skip("POSIX symlink/FIFO test")

    from manifest_rows import convention_row

    valid_manifest = json.dumps([convention_row()])
    outside_dir, secret = _outside(tmp_path, "manifest.json", valid_manifest)

    t_ok = tmp_path / "t_ok"
    (t_ok / "artifacts").mkdir(parents=True)
    (t_ok / "artifacts" / "manifest.json").write_text(valid_manifest, encoding="utf-8")
    assert collection_failed(t_ok) is False

    t1 = tmp_path / "t1"
    (t1 / "artifacts").mkdir(parents=True)
    (t1 / "artifacts" / "manifest.json").symlink_to(secret)
    assert collection_failed(t1) is True

    t2 = tmp_path / "t2"
    t2.mkdir()
    (t2 / "artifacts").symlink_to(outside_dir)
    assert collection_failed(t2) is True

    t3 = tmp_path / "t3"
    (t3 / "artifacts").mkdir(parents=True)
    os.mkfifo(t3 / "artifacts" / "manifest.json")
    assert (
        _with_alarm(2, "collection_failed hung on FIFO", lambda: collection_failed(t3))
        is True
    )


def test_safe_read_primitives_batch_evidence_and_usage_refuse_links_and_sockets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Confined reads, batch_evidence, and usage refuse links, FIFOs, and sockets."""
    if os.name != "posix":
        pytest.skip("POSIX symlink/FIFO/socket test")

    outside_dir, secret = _outside(
        tmp_path,
        "secret.json",
        json.dumps({"exception_info": {"exception_type": "VerifierTimeoutError"}}),
    )
    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    good = root / "sub" / "good.json"
    good.write_text('{"ok": true}', encoding="utf-8")
    link = root / "sub" / "link.json"
    link.symlink_to(secret)
    linked_parent = root / "linked"
    linked_parent.symlink_to(outside_dir)
    fifo = root / "sub" / "pipe.json"
    os.mkfifo(fifo)

    assert read_confined_text(good, root=root) == '{"ok": true}'
    assert read_confined_bytes(good, root=root) == b'{"ok": true}'
    assert batch_evidence._read_json(good, root=root) == {"ok": True}
    assert batch_evidence._read_json(link, root=root) is None
    assert batch_evidence._read_json(linked_parent / "secret.json", root=root) is None

    # _read_present_json treats symlink/parent-link/FIFO/socket as a final None.
    assert batch_evidence._read_present_json(good, root=root) == {"ok": True}
    assert batch_evidence._read_present_json(link, root=root) is None
    assert (
        batch_evidence._read_present_json(linked_parent / "secret.json", root=root)
        is None
    )
    assert (
        _with_alarm(
            2,
            "_read_present_json hung on FIFO",
            lambda: batch_evidence._read_present_json(fifo, root=root),
        )
        is None
    )

    # Bind a Unix domain socket in a short /tmp dir (AF_UNIX 108-byte limit).
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="ge-sock-") as sock_tmp:
        sock_root = Path(sock_tmp)
        sock_path = sock_root / "s.sock"
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(os.fspath(sock_path))
            assert batch_evidence._read_present_json(sock_path, root=sock_root) is None
            with pytest.raises(ConfinedReadRefusedError):
                read_confined_text(sock_path, root=sock_root)
        finally:
            sock.close()

    # Genuine storage OSError still propagates from _read_present_json.
    def _storage_outage(*_args, **_kwargs):
        """Simulate a retryable storage I/O error."""
        raise OSError(errno.EIO, "storage unreachable")

    monkeypatch.setattr(batch_evidence, "read_confined_text", _storage_outage)
    with pytest.raises(OSError, match="storage unreachable"):
        batch_evidence._read_present_json(good, root=root)

    with pytest.raises(ConfinedReadRefusedError):
        read_confined_text(secret, root=root)
    with pytest.raises(ConfinedReadRefusedError):
        read_confined_text(linked_parent / "secret.json", root=root)
    with pytest.raises(IsADirectoryError), open_confined_bytes(root / "sub", root=root):
        pass

    # gcp_batch.usage.verifier_timeouts refuses symlinked result.json.
    job_out = tmp_path / "job_out"
    (job_out / "t1").mkdir(parents=True)
    (job_out / "t1" / "result.json").symlink_to(secret)
    assert verifier_timeouts(job_out) == 0
