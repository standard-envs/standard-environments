"""Tests for symlink-, socket-, and FIFO-safe GE Harbor readers."""

from __future__ import annotations

import errno
import io
import json
import os
import signal
import socket
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest

from ge_cli_core.harbor import safe_read
from ge_cli_core.harbor.reward_errors import (
    INVALID_REWARD_DIMENSION,
    InvalidRewardErrors,
    collect_reward_errors,
    read_reward_errors,
)
from ge_cli_core.harbor.safe_read import (
    ConfinedReadRefusedError,
    open_confined_bytes,
    read_confined_bytes,
    read_confined_text,
)
from ge_core.gcp_batch.handle import GcpBatchHandle, PhaseRecord
from ge_core.gcp_batch.manifest import BatchPhase
from ge_core.gcp_batch.usage import (
    agent_output_counts,
    failed_collection_count,
    verifier_timeouts,
)
from ge_core.harbor import batch_evidence
from ge_core.harbor.attempt_outcome import (
    collect_agent_final_message,
    collect_agent_model_call_evidence,
    collect_verifier_stdout,
)
from ge_core.harbor.regrade_policy import collection_failed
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
        read_reward_errors(t1 / "verifier" / "reward-errors.json", root=t1)
    assert INVALID_REWARD_DIMENSION in collect_reward_errors(t1)

    t2 = tmp_path / "t2"
    (t2 / "verifier").mkdir(parents=True)
    (t2 / "verifier" / "reward-errors.json").symlink_to(tmp_path / "missing.json")
    with pytest.raises(InvalidRewardErrors):
        read_reward_errors(t2 / "verifier" / "reward-errors.json", root=t2)
    assert INVALID_REWARD_DIMENSION in collect_reward_errors(t2)

    t3 = tmp_path / "t3"
    (t3 / "verifier").mkdir(parents=True)
    os.mkfifo(t3 / "verifier" / "reward-errors.json")

    def _read_fifo() -> None:
        """Assert reading a FIFO sidecar raises InvalidRewardErrors."""
        with pytest.raises(InvalidRewardErrors):
            read_reward_errors(t3 / "verifier" / "reward-errors.json", root=t3)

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

    # Bind a Unix domain socket under ~/.cache/ge-sock (short path, <=108 bytes).
    sock_base = Path.home() / ".cache" / "ge-sock"
    sock_base.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=sock_base, prefix="s-") as sock_tmp:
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

    with monkeypatch.context() as io_patch:
        io_patch.setattr(batch_evidence, "read_confined_text", _storage_outage)
        with pytest.raises(OSError, match="storage unreachable"):
            batch_evidence._read_present_json(good, root=root)

    with pytest.raises(ConfinedReadRefusedError):
        read_confined_text(secret, root=root)
    with pytest.raises(ConfinedReadRefusedError):
        read_confined_text(linked_parent / "secret.json", root=root)
    with pytest.raises(IsADirectoryError), open_confined_bytes(root / "sub", root=root):
        pass

    # gcp_batch.usage counters refuse symlinked result.json.
    job_out = tmp_path / "job_out"
    (job_out / "t1").mkdir(parents=True)
    (job_out / "t1" / "result.json").symlink_to(secret)
    assert verifier_timeouts(job_out) == 0
    assert agent_output_counts(job_out) == (1, 0)

    # Use an exception-free completed result with missing manifest so an
    # unconfined read would count failed_collection_count == 1.
    _, secret_lost = _outside(
        tmp_path,
        "lost-result.json",
        json.dumps({"agent_result": {"n_input_tokens": 10}, "exception_info": None}),
    )
    job_lost = tmp_path / "job_lost"
    (job_lost / "t1").mkdir(parents=True)
    (job_lost / "t1" / "result.json").symlink_to(secret_lost)
    assert failed_collection_count(job_lost) == 0

    # Simulate macOS EOPNOTSUPP when opening a Unix domain socket.
    real_open = os.open

    def _eopnotsupp_on_leaf(path_arg, flags, *args, **kwargs):
        """Raise EOPNOTSUPP on leaf opens while letting directory walks succeed."""
        if not (flags & getattr(os, "O_DIRECTORY", 0)):
            raise OSError(errno.EOPNOTSUPP, "Operation not supported on socket")
        return real_open(path_arg, flags, *args, **kwargs)

    with monkeypatch.context() as mac_patch:
        mac_patch.setattr(safe_read.os, "open", _eopnotsupp_on_leaf)
        with pytest.raises(ConfinedReadRefusedError):
            read_confined_text(good, root=root)
        assert batch_evidence._read_present_json(good, root=root) is None

    # Local Path reads with a non-Path root raise TypeError so JSON helpers do
    # not swallow a forgotten root as ValueError/None.
    with pytest.raises(TypeError, match="Path root"):
        read_confined_text(good, root=None)
    with pytest.raises(TypeError, match="Path root"):
        batch_evidence._read_json(good, root=None)

    # batch_evidence._trial_dirs refuses symlinked trial dirs and result.json,
    # and read_batch_handle returns None on a symlink loop without crashing.
    trial_uuid = "11111111-2222-3333-4444-555555555555"
    outside_trial = tmp_path / "outside_batch_trial"
    outside_trial.mkdir()
    (outside_trial / "result.json").write_text(
        json.dumps({"id": trial_uuid, "trial_name": "leaked"}), encoding="utf-8"
    )
    batch_out = tmp_path / "batch_out"
    (batch_out / "t_file_link").mkdir(parents=True)
    (batch_out / "t_file_link" / "result.json").symlink_to(
        outside_trial / "result.json"
    )
    (batch_out / "t_dir_link").symlink_to(outside_trial)
    assert batch_evidence._trial_dirs(batch_out) == {}

    loop_a = tmp_path / "loop_a"
    loop_b = tmp_path / "loop_b"
    loop_a.symlink_to(loop_b)
    loop_b.symlink_to(loop_a)
    with pytest.raises(ConfinedReadRefusedError):
        safe_read.resolve_chosen_root(loop_a)
    assert batch_evidence.read_batch_handle(loop_a) is None

    # Operator-linked job_output still reads regular trials normally.
    real_out = tmp_path / "real_job_out"
    (real_out / "t1").mkdir(parents=True)
    (real_out / "t1" / "result.json").write_text(
        json.dumps({"exception_info": {"exception_type": "VerifierTimeoutError"}}),
        encoding="utf-8",
    )
    linked_out = tmp_path / "latest_out"
    linked_out.symlink_to(real_out)
    assert verifier_timeouts(linked_out) == 1


def test_path_subclass_overriding_read_methods_cannot_bypass_confinement(
    tmp_path: Path,
) -> None:
    """A Path subclass overriding read_text/read_bytes still hits confined open."""
    if os.name != "posix":
        pytest.skip("POSIX symlink test")

    _, secret = _outside(tmp_path, "host.txt", "HOST-ONLY\n")
    root = tmp_path / "confined"
    root.mkdir()
    link = root / "reward.json"
    link.symlink_to(secret)

    class SubPath(type(root)):
        """Path subclass that delegates read_text and read_bytes to super()."""

        def read_text(self, *args, **kwargs):
            """Delegate text reads to Path.read_text."""
            return super().read_text(*args, **kwargs)

        def read_bytes(self):
            """Delegate byte reads to Path.read_bytes."""
            return super().read_bytes()

    for cls in (Path, SubPath):
        with pytest.raises(ConfinedReadRefusedError):
            read_confined_text(cls(link), root=cls(root))
        with pytest.raises(ConfinedReadRefusedError):
            read_confined_bytes(cls(link), root=cls(root))

    # A symlinked root directory itself is also refused by O_NOFOLLOW.
    outside_dir = secret.parent
    linked_root = tmp_path / "linked_trial_root"
    linked_root.symlink_to(outside_dir)
    with pytest.raises(ConfinedReadRefusedError):
        read_confined_text(linked_root / "host.txt", root=linked_root)


def test_traversable_taskpath_and_inspect_batch_runs_refuse_linked_trial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Non-Path Traversables open normally; linked trials are never batch_attested."""

    class _MemoryTraversable:
        """Minimal Traversable-like TaskPath backed by in-memory bytes."""

        def is_file(self) -> bool:
            """Report presence like Traversable.is_file."""
            return True

        def open(
            self,
            mode: str = "r",
            *,
            encoding: str | None = None,
            errors: str | None = None,
        ):
            """Return an in-memory binary or text stream."""
            del encoding, errors
            if "b" in mode:
                return io.BytesIO(b"traversable")
            return io.StringIO("traversable")

    mem = _MemoryTraversable()
    assert safe_read.entry_present(mem) is True  # type: ignore[arg-type]
    assert read_confined_text(mem, root=None) == "traversable"  # type: ignore[arg-type]
    assert read_confined_bytes(mem, root=None) == b"traversable"  # type: ignore[arg-type]

    if os.name != "posix":
        pytest.skip("POSIX symlink test")

    # Build a valid Batch job tree and replace the grader trial with a symlink.
    job_id = uuid4()
    agent_tid = uuid4()
    grader_tid = uuid4()
    digest = "sha256:" + "1" * 64
    job_dir = tmp_path / str(job_id)
    agent_out = job_dir / "agent" / "jobs" / str(job_id)
    grader_out = job_dir / "grader" / "jobs" / str(job_id)
    agent_trial = agent_out / f"trial-{agent_tid.hex[:8]}"
    (agent_trial / "artifacts").mkdir(parents=True)
    (agent_trial / "artifacts" / "manifest.json").write_bytes(b'{"entries":[]}')
    (agent_trial / "result.json").write_text(
        json.dumps({"id": str(agent_tid), "verifier_result": {"rewards": {"r": 1.0}}}),
        encoding="utf-8",
    )
    (agent_trial / "lock.json").write_text(
        json.dumps({"task": {"name": "t", "digest": digest}}), encoding="utf-8"
    )
    outside_grader = tmp_path / "outside_grader_trial"
    (outside_grader / "artifacts").mkdir(parents=True)
    (outside_grader / "artifacts" / "manifest.json").write_bytes(b'{"entries":[]}')
    (outside_grader / "result.json").write_text(
        json.dumps({"id": str(grader_tid), "verifier_result": {"rewards": {"r": 1.0}}}),
        encoding="utf-8",
    )
    (outside_grader / "lock.json").write_text(
        json.dumps(
            {
                "task": {"name": "t", "digest": digest},
                "source_trial": {
                    "action": "regrade",
                    "type": "local",
                    "trial_id": str(agent_tid),
                    "task": {"name": "t", "digest": digest},
                },
            }
        ),
        encoding="utf-8",
    )
    grader_out.mkdir(parents=True)
    (grader_out / f"trial-{grader_tid.hex[:8]}").symlink_to(outside_grader)
    for phase in ("agent", "grader"):
        state = job_dir / phase / "evidence" / (".harbor-state-" + "a" * 32)
        state.mkdir(parents=True)
        (state / "hmac.key").write_bytes(b"k")
        (state / "child-exit.json").write_text("{}", encoding="utf-8")
    now = datetime(2026, 8, 28, tzinfo=UTC)
    handle = GcpBatchHandle(
        job_id=job_id,
        project="p",
        region="r",
        bucket="b",
        phase=BatchPhase.GRADER,
        agent=PhaseRecord(
            job_name="projects/p/locations/r/jobs/ge-agent",
            state="SUCCEEDED",
            harbor_status="succeeded",
            harbor_exit_code=0,
            output_digest=batch_evidence.tree_digest(job_dir / "agent"),
            created_at=now,
            ended_at=now,
        ),
        grader=PhaseRecord(
            job_name="projects/p/locations/r/jobs/ge-grader",
            state="SUCCEEDED",
            harbor_status="succeeded",
            harbor_exit_code=0,
            output_digest=batch_evidence.tree_digest(job_dir / "grader"),
            created_at=now,
            ended_at=now,
        ),
    )
    (job_dir / "handle.json").write_text(handle.model_dump_json(), encoding="utf-8")

    verdict = batch_evidence.inspect_batch_runs(
        grader_out,
        expected_platform_job_id=job_id,
        trial_ids=[grader_tid],
    )[grader_tid]
    assert verdict.authority != "batch_attested"

    # Even if phase-level digest checks pass, _trial_dirs refuses the linked
    # trial so inspect_batch_runs still rejects it as batch_source_trial_mismatch.
    monkeypatch.setattr(batch_evidence, "_job_reason", lambda *_args, **_kwargs: None)
    verdict_after_job = batch_evidence.inspect_batch_runs(
        grader_out,
        expected_platform_job_id=job_id,
        trial_ids=[grader_tid],
    )[grader_tid]
    assert verdict_after_job.authority == "invalid"
    assert verdict_after_job.reason == "batch_source_trial_mismatch"

    # A valid grader trial must not be hidden as trial_cancelled by a linked
    # cancellation receipt pointing at an outside cancellation payload.
    trial_link = grader_out / f"trial-{grader_tid.hex[:8]}"
    trial_link.unlink()
    outside_grader.rename(trial_link)
    cancel_secret = tmp_path / "outside-cancel.json"
    cancel_secret.write_bytes(batch_evidence._CANCELLATION_PAYLOAD)
    grader_state = job_dir / "grader" / "evidence" / (".harbor-state-" + "a" * 32)
    cancel_link = (
        grader_state / f"{batch_evidence._CANCELLATION_PREFIX}{grader_tid}.json"
    )
    cancel_link.symlink_to(cancel_secret)
    verdict_cancel = batch_evidence.inspect_batch_runs(
        grader_out,
        expected_platform_job_id=job_id,
        trial_ids=[grader_tid],
    )[grader_tid]
    assert verdict_cancel.authority == "batch_attested"
    assert verdict_cancel.reason is None


def test_verifier_companion_read_through_linked_task_dir_and_refuses_escape(
    tmp_path: Path,
) -> None:
    """Companions under linked task dirs work; symlinks escaping task dir do not."""
    if os.name != "posix":
        pytest.skip("POSIX symlink test")

    verifier_dir = tmp_path / "verifier"
    verifier_dir.mkdir()
    (verifier_dir / "grade_details.json").write_text(
        json.dumps(
            {
                "verifier_results": [
                    {
                        "verifier_id": "v1",
                        "score": 1.0,
                        "status": "ok",
                        "verifier_result_values": {
                            "judge_grade": "pass",
                            "grade_rationale": "ok",
                        },
                    }
                ],
                "scoring_results": {"final_score": 1.0},
            }
        ),
        encoding="utf-8",
    )

    real_task = tmp_path / "store" / "task"
    (real_task / "tests").mkdir(parents=True)
    (real_task / "tests" / "grading_config.json").write_text(
        json.dumps(
            {
                "verifiers": [
                    {
                        "verifier_id": "v1",
                        "verifier_values": {"criteria": "must match companion"},
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    linked_store = tmp_path / "linked_store"
    linked_store.symlink_to(tmp_path / "store")

    details = collect_verifier_details(verifier_dir, task_dir=linked_store / "task")
    assert details is not None
    assert details["reward"]["criteria"][0]["description"] == "must match companion"

    _, outside_cfg = _outside(
        tmp_path,
        "grading_config.json",
        json.dumps(
            {
                "verifiers": [
                    {
                        "verifier_id": "v1",
                        "verifier_values": {"criteria": "LEAKED_COMPANION"},
                    }
                ]
            }
        ),
    )
    escape_task = tmp_path / "escape_task"
    (escape_task / "tests").mkdir(parents=True)
    (escape_task / "tests" / "grading_config.json").symlink_to(outside_cfg)

    escaped = collect_verifier_details(verifier_dir, task_dir=escape_task)
    assert escaped is not None
    assert escaped["reward"]["criteria"][0]["description"] is None
