"""Tests for symlink- and FIFO-safe CLI Harbor readers and record_job (PR B)."""

from __future__ import annotations

import json
import os
import signal
import stat
from pathlib import Path

import pytest

from ge_cli._gate import _trial_exception
from ge_cli._gateway_smoke import record_job
from ge_cli._harbor import InvalidRewardFile, read_reward, resolve_trial_dirs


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


def test_cli_read_reward_refuses_symlinks_dangling_links_and_fifos(
    tmp_path: Path,
) -> None:
    """CLI read_reward raises InvalidRewardFile on links, linked parents, and FIFOs."""
    if os.name != "posix":
        pytest.skip("POSIX symlink/FIFO test")

    outside = tmp_path / "outside"
    outside.mkdir()
    secret_reward = outside / "reward.json"
    secret_reward.write_text('{"reward": 1.0}\n', encoding="utf-8")

    j1 = tmp_path / "j1"
    (j1 / "t1" / "verifier").mkdir(parents=True)
    (j1 / "t1" / "result.json").write_text('{"trial_name": "t1"}', encoding="utf-8")
    (j1 / "t1" / "verifier" / "reward.json").symlink_to(secret_reward)
    with pytest.raises(InvalidRewardFile):
        read_reward(j1)

    j2 = tmp_path / "j2"
    (j2 / "t2" / "verifier").mkdir(parents=True)
    (j2 / "t2" / "result.json").write_text('{"trial_name": "t2"}', encoding="utf-8")
    (j2 / "t2" / "verifier" / "reward.json").symlink_to(tmp_path / "missing.json")
    with pytest.raises(InvalidRewardFile):
        read_reward(j2)

    j3 = tmp_path / "j3"
    (j3 / "t3").mkdir(parents=True)
    (j3 / "t3" / "result.json").write_text('{"trial_name": "t3"}', encoding="utf-8")
    (j3 / "t3" / "verifier").symlink_to(outside)
    with pytest.raises(InvalidRewardFile):
        read_reward(j3)

    j4 = tmp_path / "j4"
    (j4 / "t4" / "verifier").mkdir(parents=True)
    (j4 / "t4" / "result.json").write_text('{"trial_name": "t4"}', encoding="utf-8")
    os.mkfifo(j4 / "t4" / "verifier" / "reward.json")

    def _read_fifo() -> None:
        """Assert reading a FIFO reward file raises InvalidRewardFile."""
        with pytest.raises(InvalidRewardFile):
            read_reward(j4)

    _with_alarm(2, "read_reward hung on FIFO", _read_fifo)


def test_cli_resolve_trial_dirs_and_trial_exception_ignore_symlinked_result(
    tmp_path: Path,
) -> None:
    """CLI trial discovery and exception reading refuse symlinked result.json."""
    if os.name != "posix":
        pytest.skip("POSIX symlink test")

    outside = tmp_path / "outside"
    outside.mkdir()
    secret_result = outside / "result.json"
    secret_result.write_text(
        json.dumps(
            {
                "trial_name": "leaked",
                "exception_info": {
                    "exception_type": "AgentTimeoutError",
                    "exception_message": "leaked",
                },
            }
        ),
        encoding="utf-8",
    )

    job_dir = tmp_path / "job"
    (job_dir / "t1").mkdir(parents=True)
    (job_dir / "t1" / "result.json").symlink_to(secret_result)
    assert resolve_trial_dirs(job_dir) == ()
    assert _trial_exception(job_dir / "t1") is None


def test_gateway_smoke_record_job_skips_links_and_fifos_and_refuses_linked_result(
    tmp_path: Path,
) -> None:
    """record_job skips links/FIFOs with redacted provenance, fails on linked result."""
    if os.name != "posix":
        pytest.skip("POSIX symlink/FIFO test")

    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.txt"
    secret.write_text("HOST_SMOKE_SECRET\n", encoding="utf-8")
    secret_key = "sk-live-smoke-key-98765"

    job1 = tmp_path / "job1"
    (job1 / "t1" / "agent").mkdir(parents=True)
    (job1 / "t1" / "artifacts" / "vendor").mkdir(parents=True)
    (job1 / "t1" / "result.json").write_text(
        json.dumps(
            {"id": "1", "trial_name": "t1", "started_at": "2026-12-07T00:00:00Z"}
        ),
        encoding="utf-8",
    )
    good_script = job1 / "t1" / "agent" / "run.sh"
    good_script.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    good_script.chmod(0o755)
    fixed_mtime_ns = 1_700_000_000_000_000_000
    os.utime(good_script, ns=(fixed_mtime_ns, fixed_mtime_ns))

    # Links under artifacts/ (including one named result.json and one whose
    # filename embeds a secret + newline) and FIFOs are skipped, not fatal.
    (job1 / "t1" / "artifacts" / "vendor" / "ver.txt").symlink_to(secret)
    (job1 / "t1" / "artifacts" / "result.json").symlink_to(secret)
    (job1 / "t1" / "agent" / f"leak-{secret_key}\n`bad`.txt").symlink_to(secret)
    os.mkfifo(job1 / "t1" / "agent" / "pipe.txt")
    rec1 = tmp_path / "rec1"

    dest = _with_alarm(
        2,
        "record_job hung on FIFO",
        lambda: record_job(
            job1,
            record_dir=rec1,
            tag="smoke",
            proof_note="test",
            secrets=[secret_key],
        ),
    )
    copied_script = dest / "t1" / "agent" / "run.sh"
    assert copied_script.read_text(encoding="utf-8") == "#!/bin/sh\necho ok\n"
    assert stat.S_IMODE(copied_script.stat().st_mode) == 0o755
    assert copied_script.stat().st_mtime_ns == fixed_mtime_ns
    assert not (dest / "t1" / "artifacts" / "vendor" / "ver.txt").exists()
    assert not (dest / "t1" / "artifacts" / "result.json").exists()
    assert not (dest / "t1" / "agent" / "pipe.txt").exists()
    provenance = (dest / "PROVENANCE.md").read_text(encoding="utf-8")
    assert "t1/artifacts/vendor/ver.txt" in provenance
    assert "t1/artifacts/result.json" in provenance
    assert "t1/agent/pipe.txt" in provenance
    assert secret_key not in provenance
    assert "[redacted-gateway-key]" in provenance

    # A symlink in the place of trial-level result.json still fails with ValueError.
    job2 = tmp_path / "job2"
    (job2 / "t2").mkdir(parents=True)
    secret_result = outside / "result.json"
    secret_result.write_text(
        json.dumps(
            {"id": "2", "trial_name": "t2", "started_at": "2026-12-07T00:00:00Z"}
        ),
        encoding="utf-8",
    )
    (job2 / "t2" / "result.json").symlink_to(secret_result)
    rec2 = tmp_path / "rec2"
    with pytest.raises(ValueError, match="non-regular result.json"):
        record_job(job2, record_dir=rec2, tag="smoke", proof_note="test")
    assert not rec2.exists()
