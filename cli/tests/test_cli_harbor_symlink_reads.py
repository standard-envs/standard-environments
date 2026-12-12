"""Tests for symlink- and FIFO-safe CLI Harbor readers and record_job."""

from __future__ import annotations

import json
import os
import signal
import stat
from pathlib import Path

import pytest

from ge_cli._gate import _trial_exception
from ge_cli._gateway_smoke import _copy_regular_tree, record_job
from ge_cli._harbor import (
    InvalidRewardFile,
    read_reward,
    read_reward_errors,
    resolve_trial_dir,
    resolve_trial_dirs,
)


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


def test_cli_read_reward_refuses_a_symlinked_reward_txt(tmp_path: Path) -> None:
    """CLI read_reward raises InvalidRewardFile on a linked reward.txt."""
    if os.name != "posix":
        pytest.skip("POSIX symlink test")

    outside = tmp_path / "outside.txt"
    outside.write_text("1\n", encoding="utf-8")
    job = tmp_path / "job"
    (job / "t" / "verifier").mkdir(parents=True)
    (job / "t" / "result.json").write_text('{"trial_name": "t"}', encoding="utf-8")
    (job / "t" / "verifier" / "reward.txt").symlink_to(outside)
    with pytest.raises(InvalidRewardFile):
        read_reward(job)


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
    (job_dir / "t1" / "verifier").mkdir(parents=True)
    (job_dir / "t1" / "result.json").symlink_to(secret_result)
    (job_dir / "t1" / "verifier" / "reward.json").write_text(
        '{"s": 1.0}', encoding="utf-8"
    )
    assert resolve_trial_dirs(job_dir) == ()
    assert resolve_trial_dir(job_dir) == job_dir / "t1"
    assert _trial_exception(job_dir / "t1") is None


def test_gateway_smoke_record_job_skips_links_and_fifos(tmp_path: Path) -> None:
    """record_job skips links/FIFOs with redacted provenance; linked results drop."""
    if os.name != "posix":
        pytest.skip("POSIX symlink/FIFO test")

    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.txt"
    secret.write_text("HOST_SMOKE_SECRET\n", encoding="utf-8")
    secret_prefix = "sk-live"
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
            secrets=[secret_prefix, secret_key],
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
    assert "-smoke-key-98765" not in provenance
    assert "[redacted-gateway-key]" in provenance
    assert "``t1/agent/leak-[redacted-gateway-key]\\n`bad`.txt``" in provenance

    # A symlinked result.json is skipped in record_job (never copied) and
    # dropped by resolve_trial_dirs so run_gateway_smoke sees 0 trials.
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
    assert resolve_trial_dirs(job2) == ()
    rec2 = tmp_path / "rec2"
    dest2 = record_job(job2, record_dir=rec2, tag="smoke", proof_note="test")
    assert not (dest2 / "t2" / "result.json").exists()
    assert "t2/result.json" in (dest2 / "PROVENANCE.md").read_text(encoding="utf-8")

    # An existing destination holding files fails without removing or modifying it.
    existing_dest = tmp_path / "existing_record"
    existing_dest.mkdir()
    sentinel = existing_dest / "keep.txt"
    sentinel.write_text("first-run\n", encoding="utf-8")
    with pytest.raises(FileExistsError):
        _copy_regular_tree(job1, existing_dest)
    assert sentinel.read_text(encoding="utf-8") == "first-run\n"


def test_read_reward_does_not_borrow_older_trial_when_newest_result_is_symlink(
    tmp_path: Path,
) -> None:
    """Refusing a newest symlinked result.json must not borrow an older reward."""
    if os.name != "posix":
        pytest.skip("POSIX symlink test")

    outside = tmp_path / "outside"
    outside.mkdir()
    secret_result = outside / "result.json"
    secret_result.write_text(
        json.dumps(
            {"trial_name": "leaked", "verifier_result": {"rewards": {"s": 1.0}}}
        ),
        encoding="utf-8",
    )

    job_dir = tmp_path / "job"
    old_trial = job_dir / "t_old"
    (old_trial / "verifier").mkdir(parents=True)
    old_result = old_trial / "result.json"
    old_result.write_text(
        json.dumps({"trial_name": "t_old", "verifier_result": {"rewards": {"s": 1.0}}}),
        encoding="utf-8",
    )
    (old_trial / "verifier" / "reward.json").write_text('{"s": 1.0}', encoding="utf-8")
    os.utime(old_result, (1_700_000_000, 1_700_000_000))

    new_trial = job_dir / "t_new"
    (new_trial / "verifier").mkdir(parents=True)
    new_result = new_trial / "result.json"
    new_result.symlink_to(secret_result)
    (new_trial / "verifier" / "reward-errors.json").write_text(
        json.dumps(
            {
                "s": {
                    "status": "errored",
                    "kind": "judge",
                    "error": "judge failed",
                    "attempts": 1,
                }
            }
        ),
        encoding="utf-8",
    )
    os.utime(new_result, (1_700_000_100, 1_700_000_100), follow_symlinks=False)

    assert resolve_trial_dir(job_dir) == new_trial
    with pytest.raises(FileNotFoundError):
        read_reward(job_dir)
    assert "s" in read_reward_errors(job_dir)


def test_operator_linked_job_folder_still_reads_normally(tmp_path: Path) -> None:
    """An operator-chosen symlink to a real job folder must still read normally."""
    if os.name != "posix":
        pytest.skip("POSIX symlink test")

    real_job = tmp_path / "real_job"
    trial = real_job / "t1"
    (trial / "verifier").mkdir(parents=True)
    (trial / "result.json").write_text(
        json.dumps(
            {
                "id": "1",
                "trial_name": "t1",
                "started_at": "2026-12-07T00:00:00Z",
                "verifier_result": {"rewards": {"score": 1.0}},
            }
        ),
        encoding="utf-8",
    )
    (trial / "verifier" / "reward.json").write_text('{"score": 1.0}', encoding="utf-8")

    linked_job = tmp_path / "latest"
    linked_job.symlink_to(real_job)

    assert resolve_trial_dir(linked_job) == trial.resolve()
    assert resolve_trial_dirs(linked_job) == (trial.resolve(),)
    assert read_reward(linked_job) == {"score": 1.0}
    assert (
        _trial_exception(resolve_trial_dir(linked_job), root=linked_job.resolve())
        is None
    )
    rec = tmp_path / "rec_linked"
    dest = record_job(linked_job, record_dir=rec, tag="linked", proof_note="ok")
    assert (dest / "t1" / "result.json").is_file()


def test_trial_discovery_ignores_regular_nested_result_files(tmp_path: Path) -> None:
    """Regular TrialResult-shaped result.json under artifacts/ or agent/ is ignored."""
    job_dir = tmp_path / "job"
    trial = job_dir / "t1"
    (trial / "artifacts").mkdir(parents=True)
    (trial / "agent").mkdir(parents=True)
    payload = json.dumps(
        {
            "id": "1",
            "trial_name": "t1",
            "agent_info": {"name": "codex"},
            "verifier_result": {"rewards": {"score": 1.0}},
        }
    )
    top_result = trial / "result.json"
    top_result.write_text(payload, encoding="utf-8")
    os.utime(top_result, (1_700_000_000, 1_700_000_000))

    for idx, subdir in enumerate(("artifacts", "agent"), start=1):
        nested = trial / subdir / "result.json"
        nested.write_text(payload, encoding="utf-8")
        os.utime(nested, (1_700_000_000 + idx * 10, 1_700_000_000 + idx * 10))

    assert resolve_trial_dirs(job_dir) == (trial.resolve(),)
    assert resolve_trial_dir(job_dir) == trial.resolve()


def test_read_reward_ignores_reward_files_under_agent_and_artifacts(
    tmp_path: Path,
) -> None:
    """Fallback reward discovery ignores agent-writable agent/ and artifacts/ dirs."""
    job_dir = tmp_path / "job"
    trial = job_dir / "t1"
    (trial / "verifier").mkdir(parents=True)
    (trial / "result.json").write_text(
        json.dumps({"trial_name": "t1"}), encoding="utf-8"
    )
    for rel, content in (
        ("agent/reward.txt", "1\n"),
        ("artifacts/reward.txt", "1\n"),
        ("agent/reward.json", '{"reward": 1.0}'),
        ("steps/1/artifacts/reward.txt", "1\n"),
    ):
        target = trial / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    with pytest.raises(FileNotFoundError):
        read_reward(job_dir)


def test_resolve_trial_dir_ignores_agent_and_artifacts_reward_files(
    tmp_path: Path,
) -> None:
    """No-result.json fallback never anchors on agent/ or artifacts/ reward files."""
    job_dir = tmp_path / "job"
    real_trial = job_dir / "t_real"
    (real_trial / "verifier").mkdir(parents=True)
    real_reward = real_trial / "verifier" / "reward.txt"
    real_reward.write_text("0.5\n", encoding="utf-8")
    os.utime(real_reward, (1_700_000_000, 1_700_000_000))

    fake_trial = job_dir / "t_fake"
    for idx, subdir in enumerate(("artifacts", "agent"), start=1):
        target = fake_trial / subdir / "reward.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("1\n", encoding="utf-8")
        stamp = 1_700_000_000 + idx * 10
        os.utime(target, (stamp, stamp))

    assert resolve_trial_dir(job_dir) == real_trial.resolve()
    assert read_reward(job_dir) == {"reward": 0.5}


def test_read_reward_reads_steps_named_agent_or_artifacts(tmp_path: Path) -> None:
    """Multi-step trials with steps named agent or artifacts read verifier rewards."""
    for step_name, reward_name, body, expected in (
        ("agent", "reward.txt", "1\n", 1.0),
        ("artifacts", "reward.json", '{"reward": 0.75}', 0.75),
    ):
        job_dir = tmp_path / f"job_{step_name}"
        trial = job_dir / "t1"
        trial.mkdir(parents=True)
        (trial / "result.json").write_text(
            json.dumps({"trial_name": "t1"}), encoding="utf-8"
        )
        older = trial / "steps" / "first" / "verifier" / "reward.json"
        older.parent.mkdir(parents=True)
        older.write_text('{"reward": 0.0}', encoding="utf-8")
        os.utime(older, (1_700_000_100, 1_700_000_100))

        newer = trial / "steps" / step_name / "verifier" / reward_name
        newer.parent.mkdir(parents=True)
        newer.write_text(body, encoding="utf-8")
        os.utime(newer, (1_700_000_200, 1_700_000_200))

        for forged_dir, stamp in (
            ("agent", 1_700_000_300),
            ("artifacts", 1_700_000_400),
        ):
            forged = trial / "steps" / step_name / forged_dir / "reward.txt"
            forged.parent.mkdir(parents=True)
            forged.write_text("0.25\n", encoding="utf-8")
            os.utime(forged, (stamp, stamp))

        assert read_reward(job_dir) == {"reward": expected}


def test_resolve_trial_dir_accepts_step_named_agent_and_rejects_agent_dir(
    tmp_path: Path,
) -> None:
    """No-result.json fallback anchors on steps/agent/verifier, never agent/verifier."""
    job_dir = tmp_path / "job"
    real_trial = job_dir / "t_real"
    real_reward = real_trial / "steps" / "agent" / "verifier" / "reward.txt"
    real_reward.parent.mkdir(parents=True)
    real_reward.write_text("0.5\n", encoding="utf-8")
    os.utime(real_reward, (1_700_000_100, 1_700_000_100))

    fake_trial = job_dir / "t_fake"
    for rel, stamp in (
        ("steps/agent/artifacts/reward.txt", 1_700_000_200),
        ("agent/verifier/reward.txt", 1_700_000_300),
    ):
        forged = fake_trial / rel
        forged.parent.mkdir(parents=True)
        forged.write_text("1\n", encoding="utf-8")
        os.utime(forged, (stamp, stamp))

    assert resolve_trial_dir(job_dir) == real_trial.resolve()
    assert read_reward(job_dir) == {"reward": 0.5}
