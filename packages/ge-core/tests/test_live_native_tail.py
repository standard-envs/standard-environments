from __future__ import annotations

import hashlib
import json
import os
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import ANY

import pytest

import ge_core.live.native_tail as native_tail_module
from ge_cli_core.native_projection_registry import agent_log_name
from ge_core.live.native_tail import (
    CodexNativeTailer,
    NativeTailResult,
    RawTextNativeTailer,
    TailLimitError,
    decode_final_record,
)
from ge_core.live_trajectory import (
    LiveStepBatch,
    LiveTailCursor,
    append_step_batch,
    read_latest_step_batch,
    write_tail_cursor,
)

RAW_AGENT = "terminus-2"
FIXTURES = Path(__file__).parent / "fixtures"


def _event(event_type: str, payload: dict, *, timestamp: str = "t1") -> str:
    return json.dumps(
        {"timestamp": timestamp, "type": event_type, "payload": payload},
        separators=(",", ":"),
    )


def _message(role: str, text: str, *, timestamp: str = "t1") -> str:
    return _event(
        "response_item",
        {"type": "message", "role": role, "content": [{"text": text}]},
        timestamp=timestamp,
    )


def _token_count(total: int = 42) -> str:
    return _event(
        "event_msg",
        {
            "type": "token_count",
            "info": {"total_token_usage": {"total_tokens": total}},
        },
    )


def _native_trial(tmp_path: Path, name: str = "task__trial") -> tuple[Path, Path]:
    trial = tmp_path / name
    sessions = trial / "agent" / "sessions" / "2026" / "08" / "19"
    sessions.mkdir(parents=True)
    return trial, sessions / "rollout.jsonl"


def test_incremental_tail_commits_only_complete_projector_groups(
    tmp_path: Path,
) -> None:
    estimates: list[tuple[str | None, dict]] = []
    trial, native = _native_trial(tmp_path)
    native.write_text(
        _event("turn_context", {"model": "gpt-5-mini"})
        + "\n"
        + _message("user", "first", timestamp="t1")
        + "\n"
    )

    def estimate(model: str | None, usage: dict) -> float:
        """Record the usage priced for each completed group."""
        estimates.append((model, usage))
        return 0.25

    tailer = CodexNativeTailer(estimate_cost=estimate)

    first = tailer.tail(trial, last_step_id=0)
    assert [step["message"] for step in first.projection.steps] == ["first"]
    assert first.cursor is not None
    first_offset = first.cursor.offset
    assert first.cursor.event_count == 2

    with native.open("a") as stream:
        stream.write(_message("assistant", "pending", timestamp="t2"))
    pending = tailer.tail(trial, last_step_id=1)
    assert pending.projection.steps == []
    assert pending.cursor is not None and pending.cursor.offset == first_offset

    with native.open("a") as stream:
        stream.write("\n" + _token_count() + "\n")
    completed = tailer.tail(trial, last_step_id=1)
    assert [step["message"] for step in completed.projection.steps] == ["pending"]
    assert completed.projection.total_tokens == 42
    assert completed.projection.estimated_cost_usd == 0.25
    assert completed.cursor is not None and completed.cursor.event_count == 4
    assert estimates == [("gpt-5-mini", {"total_tokens": 42})]


def test_restart_resumes_from_durable_batch_without_replay(tmp_path: Path) -> None:
    trial, native = _native_trial(tmp_path)
    native.write_text(
        _event("turn_context", {"model": "gpt-5-mini"})
        + "\n"
        + _token_count(42)
        + "\n"
        + _message("user", "first", timestamp="t1")
        + "\n"
    )

    def estimate(_model, usage):
        return usage["total_tokens"] / 100

    first = CodexNativeTailer(estimate_cost=estimate).tail(trial, last_step_id=0)
    assert first.cursor is not None
    append_step_batch(
        trial,
        LiveStepBatch(
            cursor=first.cursor,
            steps=first.projection.steps,
            last_step_id=1,
            model_name=first.projection.agent["model_name"],
            total_tokens=first.projection.total_tokens,
            estimated_cost_usd=first.projection.estimated_cost_usd,
        ),
    )
    with native.open("a") as stream:
        stream.write(_message("user", "second", timestamp="t2") + "\n")

    resumed = CodexNativeTailer().tail(trial, last_step_id=1)

    assert resumed.projection.steps == [
        {"step_id": 2, "timestamp": "t2", "source": "user", "message": "second"}
    ]
    assert resumed.cursor is not None
    assert resumed.cursor.source == "agent/sessions/2026/08/19/rollout.jsonl"
    assert resumed.cursor.checkpoint_sha256.startswith("sha256:")
    assert resumed.cursor.event_count == 4
    assert resumed.projection.agent["model_name"] == "gpt-5-mini"
    assert resumed.projection.total_tokens == 42
    assert resumed.projection.estimated_cost_usd == 0.42


def test_fresh_usage_invalidates_restored_cost_without_identity_assumptions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trial, native = _native_trial(tmp_path)
    native.write_text(_token_count(42) + "\n" + _message("user", "first") + "\n")
    first = CodexNativeTailer().tail(trial, last_step_id=0)
    assert first.cursor is not None
    append_step_batch(
        trial,
        LiveStepBatch(
            cursor=first.cursor,
            steps=first.projection.steps,
            last_step_id=1,
            total_tokens=42,
            estimated_cost_usd=0.42,
        ),
    )
    with native.open("a") as stream:
        stream.write(_event("mutate_usage", {}) + "\n")
    original_feed = native_tail_module.IncrementalCodexProjector.feed_line

    def mutate_in_place(projector, line: str, *, strict: bool = False):
        if '"type":"mutate_usage"' in line:
            assert projector.total_usage is not None
            projector.total_usage["total_tokens"] = 84
            return []
        return original_feed(projector, line, strict=strict)

    monkeypatch.setattr(
        native_tail_module.IncrementalCodexProjector, "feed_line", mutate_in_place
    )

    resumed = CodexNativeTailer(
        estimate_cost=lambda _model, usage: usage["total_tokens"] / 100
    ).tail(trial, last_step_id=1)

    assert resumed.projection.total_tokens == 84
    assert resumed.projection.estimated_cost_usd == 0.84


@pytest.mark.parametrize("last_step_id", [0, 2])
def test_restart_refuses_a_cursor_with_a_different_step_generation(
    tmp_path: Path, last_step_id: int
) -> None:
    trial, native = _native_trial(tmp_path)
    native.write_text(_message("user", "first") + "\n")
    first = CodexNativeTailer().tail(trial, last_step_id=0)
    assert first.cursor is not None
    append_step_batch(
        trial,
        LiveStepBatch(
            cursor=first.cursor, steps=first.projection.steps, last_step_id=1
        ),
    )

    with pytest.raises(TailLimitError, match="native cursor"):
        CodexNativeTailer().tail(trial, last_step_id=last_step_id)


def test_restart_after_rotation_resumes_with_the_next_step_id(tmp_path: Path) -> None:
    trial, native = _native_trial(tmp_path)
    native.write_text(_message("user", "before") + "\n")
    first = CodexNativeTailer().tail(trial, last_step_id=0)
    assert first.cursor is not None
    append_step_batch(
        trial,
        LiveStepBatch(
            cursor=first.cursor, steps=first.projection.steps, last_step_id=1
        ),
    )
    replacement = native.with_suffix(".new")
    replacement.write_text(_message("user", "after", timestamp="t2") + "\n")
    replacement.replace(native)

    resumed = CodexNativeTailer().tail(trial, last_step_id=1)

    assert resumed.projection.steps == [
        {"step_id": 2, "timestamp": "t2", "source": "user", "message": "after"}
    ]


def test_restart_after_switching_to_a_newer_named_log_keeps_generation(
    tmp_path: Path,
) -> None:
    trial, native = _native_trial(tmp_path)
    native.write_text(_message("user", "before") + "\n")
    first = CodexNativeTailer().tail(trial, last_step_id=0)
    assert first.cursor is not None
    append_step_batch(
        trial,
        LiveStepBatch(
            cursor=first.cursor, steps=first.projection.steps, last_step_id=1
        ),
    )
    newer = native.parent / "zz-new-rollout.jsonl"
    newer.write_text(_message("user", "after", timestamp="t2") + "\n")

    resumed = CodexNativeTailer().tail(trial, last_step_id=1)

    assert resumed.projection.steps == [
        {"step_id": 2, "timestamp": "t2", "source": "user", "message": "after"}
    ]
    assert resumed.cursor is not None
    assert resumed.cursor.source.endswith("zz-new-rollout.jsonl")


def test_stale_in_memory_tailer_rebases_to_newer_durable_generation(
    tmp_path: Path,
) -> None:
    trial, native = _native_trial(tmp_path)
    native.write_text(_message("user", "first", timestamp="t1") + "\n")
    stale = CodexNativeTailer()
    first = stale.tail(trial, last_step_id=0)
    assert first.cursor is not None
    append_step_batch(
        trial,
        LiveStepBatch(
            cursor=first.cursor,
            steps=first.projection.steps,
            last_step_id=1,
        ),
    )
    with native.open("a") as stream:
        stream.write(_message("user", "second", timestamp="t2") + "\n")
    current = CodexNativeTailer().tail(trial, last_step_id=1)
    assert current.cursor is not None
    append_step_batch(
        trial,
        LiveStepBatch(
            cursor=current.cursor,
            steps=current.projection.steps,
            last_step_id=2,
        ),
    )

    reconciled = stale.tail(trial, last_step_id=2)

    assert reconciled.projection.steps == []
    assert reconciled.cursor == current.cursor


def test_restart_without_matching_durable_cursor_never_replays(tmp_path: Path) -> None:
    trial, native = _native_trial(tmp_path)
    native.write_text(_message("user", "already published") + "\n")

    with pytest.raises(TailLimitError, match="durable native cursor"):
        CodexNativeTailer().tail(trial, last_step_id=1)


def test_invalid_durable_cursor_fails_closed_even_at_generation_zero(
    tmp_path: Path,
) -> None:
    trial, native = _native_trial(tmp_path)
    native.write_text(_message("user", "must not replay") + "\n")
    native_stat = native.stat()
    write_tail_cursor(
        trial,
        LiveTailCursor(
            source=str(native.relative_to(trial)),
            device=native_stat.st_dev,
            inode=native_stat.st_ino,
            offset=native_stat.st_size,
            checkpoint_sha256=f"sha256:{'0' * 64}",
            event_count=1,
        ),
    )

    with pytest.raises(TailLimitError, match="native cursor"):
        CodexNativeTailer().tail(trial, last_step_id=0)


def test_generationless_standalone_cursor_is_never_resume_authority(
    tmp_path: Path,
) -> None:
    trial, native = _native_trial(tmp_path)
    native.write_text(_message("user", "must not replay") + "\n")
    cursor = CodexNativeTailer().tail(trial, last_step_id=0).cursor
    assert cursor is not None
    write_tail_cursor(trial, cursor)

    with pytest.raises(TailLimitError, match="generationless"):
        CodexNativeTailer().tail(trial, last_step_id=0)


def test_rotation_resets_source_state_without_reusing_step_ids(tmp_path: Path) -> None:
    trial, native = _native_trial(tmp_path)
    native.write_text(_message("user", "before") + "\n")
    tailer = CodexNativeTailer()
    first = tailer.tail(trial, last_step_id=0)
    assert first.projection.steps[0]["step_id"] == 1

    replacement = native.with_suffix(".new")
    replacement.write_text(_message("user", "after", timestamp="t2") + "\n")
    replacement.replace(native)
    rotated = tailer.tail(trial, last_step_id=1)

    assert rotated.projection.steps == [
        {"step_id": 2, "timestamp": "t2", "source": "user", "message": "after"}
    ]


def test_in_place_rewrite_of_committed_history_fails_closed(tmp_path: Path) -> None:
    trial, native = _native_trial(tmp_path)
    original = _message("user", "before") + "\n"
    replacement = _message("user", "secret") + "\n"
    assert len(original) == len(replacement)
    native.write_text(original)
    tailer = CodexNativeTailer()
    assert tailer.tail(trial, last_step_id=0).projection.steps
    native.write_text(replacement)

    with pytest.raises(TailLimitError, match="history changed"):
        tailer.tail(trial, last_step_id=1)


@pytest.mark.parametrize("unsafe", ["hardlink", "fifo"])
def test_native_source_refuses_unsafe_file_types_and_links(
    tmp_path: Path, unsafe: str
) -> None:
    trial, native = _native_trial(tmp_path)
    outside = tmp_path / "outside.jsonl"
    outside.write_text(_message("user", "outside") + "\n")
    if unsafe == "hardlink":
        os.link(outside, native)
    else:
        os.mkfifo(native)

    with pytest.raises(TailLimitError, match="safe regular file"):
        CodexNativeTailer().tail(trial, last_step_id=0)


def test_native_directory_symlink_is_refused_without_reading_outside(
    tmp_path: Path,
) -> None:
    trial = tmp_path / "task__trial"
    (trial / "agent").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "rollout.jsonl").write_text(_message("user", "secret") + "\n")
    (trial / "agent" / "sessions").symlink_to(outside, target_is_directory=True)

    with pytest.raises(TailLimitError, match="safe directory"):
        CodexNativeTailer().tail(trial, last_step_id=0)


def test_world_writable_native_directory_uses_descriptor_and_file_authority(
    tmp_path: Path,
) -> None:
    trial, native = _native_trial(tmp_path)
    native.write_text(_message("user", "inside") + "\n")
    native.parent.chmod(0o777)

    result = CodexNativeTailer().tail(trial, last_step_id=0)

    assert [step["message"] for step in result.projection.steps] == ["inside"]


def test_native_tailer_enforces_the_active_tail_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tailer follows at most MAX_ACTIVE_TAILS trials at once."""
    first_trial, first_native = _native_trial(tmp_path, "first__trial")
    first_native.write_text(_message("user", "long") + "\n")
    monkeypatch.setattr(native_tail_module, "MAX_ACTIVE_TAILS", 1)
    tailer = CodexNativeTailer()
    tailer.tail(first_trial, last_step_id=0)
    second_trial, second_native = _native_trial(tmp_path, "second__trial")
    second_native.write_text(_message("user", "second") + "\n")
    with pytest.raises(TailLimitError, match="active native tail limit"):
        tailer.tail(second_trial, last_step_id=0)

    tailer.evict(first_trial)
    assert tailer.active_tail_count == 0
    assert tailer.tail(second_trial, last_step_id=0).projection.steps


def test_missing_trial_is_not_yet_available(tmp_path: Path) -> None:
    result = CodexNativeTailer().tail(tmp_path / "not-created", last_step_id=0)

    assert result.projection.steps == []
    assert result.cursor is None
    assert result.projection.agent == {
        "name": "codex",
        "version": "unknown",
        "model_name": None,
        "extra": {},
    }


class _ForeignStat:
    """A stat result whose owner is another uid; every other field is the real one."""

    def __init__(self, real: os.stat_result) -> None:
        """Wrap *real*, reporting the next uid up as its owner."""
        self._real = real
        self.st_uid = real.st_uid + 1

    def __getattr__(self, name: str) -> object:
        """Every field but `st_uid`, from the real result."""
        return getattr(self._real, name)


class _ForeignOwnerOs:
    """`os` as native_tail sees it when Harbor's non-root agent user wrote every file
    and directory: `fstat` reports another owner, and `fchmod` is refused."""

    def __init__(self, *, chmod_refused: bool = False) -> None:
        """When *chmod_refused*, `fchmod` fails as it does on another user's file."""
        self._chmod_refused = chmod_refused

    def __getattr__(self, name: str) -> object:
        """Every other `os` function, unchanged."""
        return getattr(os, name)

    def fstat(self, descriptor: int) -> _ForeignStat:
        """The descriptor's stat, owned by another uid."""
        return _ForeignStat(os.fstat(descriptor))

    def fchmod(self, descriptor: int, mode: int) -> None:
        """Change the mode, or refuse as the kernel does for a non-owner."""
        if self._chmod_refused:
            raise PermissionError("not the file's owner")
        os.fchmod(descriptor, mode)


def _as_another_uid(
    monkeypatch: pytest.MonkeyPatch, *, chmod_refused: bool = False
) -> None:
    """Make every file and directory read as written by another uid, as when Harbor
    runs the agent as a task's non-root `[agent] user` and the tailer runs as root."""
    monkeypatch.setattr(
        native_tail_module, "os", _ForeignOwnerOs(chmod_refused=chmod_refused)
    )


def test_codex_session_written_by_a_non_root_agent_user_is_tailed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The agent user creates the session directories and file, so neither is owned by
    the tailer; ownership is no part of what makes the read safe."""
    trial, native = _native_trial(tmp_path)
    native.write_text(_message("user", "live") + "\n")
    _as_another_uid(monkeypatch)

    result = CodexNativeTailer().tail(trial, last_step_id=0)

    assert [step["message"] for step in result.projection.steps] == ["live"]


def test_claude_code_transcript_written_by_a_non_root_agent_user_is_tailed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """claude-code tees its stream into `agent/claude-code.txt` as the task's agent."""
    trial, transcript = _raw_trial(tmp_path, agent="claude-code")
    init = {"type": "system", "subtype": "init", "model": "claude-haiku-5-5"}
    transcript.write_text(json.dumps(init) + "\n")
    _as_another_uid(monkeypatch)

    result = RawTextNativeTailer().tail(trial, last_step_id=0, agent_name="claude-code")

    assert result.projection.agent["model_name"] == "claude-haiku-5-5"


def test_verifier_stdout_written_by_another_user_is_tailed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A task's verifier user writes its stdout the same way."""
    trial = tmp_path / "task__trial"
    (trial / "verifier").mkdir(parents=True)
    (trial / "verifier" / "test-stdout.txt").write_text("grading\n")
    _as_another_uid(monkeypatch)

    result = RawTextNativeTailer().tail_verifier(
        trial, last_step_id=0, agent_name=RAW_AGENT
    )

    assert result.projection.steps[-1]["message"] == "grading\n"


def test_a_group_writable_file_of_another_user_is_tightened_not_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 0664 log from the agent user is narrowed like the tailer's own would be."""
    previous = os.umask(0o002)
    try:
        trial, native = _native_trial(tmp_path)
        native.write_text(_message("user", "group") + "\n")
    finally:
        os.umask(previous)
    _as_another_uid(monkeypatch)

    result = CodexNativeTailer().tail(trial, last_step_id=0)

    assert result.projection.steps[0]["message"] == "group"
    assert native.stat().st_mode & 0o022 == 0


def test_a_group_writable_file_the_tailer_cannot_narrow_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A non-root tailer cannot fchmod another user's 0664 log, so it is not read."""
    previous = os.umask(0o002)
    try:
        trial, native = _native_trial(tmp_path)
        native.write_text(_message("user", "group") + "\n")
    finally:
        os.umask(previous)
    _as_another_uid(monkeypatch, chmod_refused=True)

    with pytest.raises(TailLimitError, match="safe regular file"):
        CodexNativeTailer().tail(trial, last_step_id=0)


def test_owner_file_from_group_writable_umask_is_tightened(tmp_path: Path) -> None:
    previous = os.umask(0o002)
    try:
        trial, native = _native_trial(tmp_path)
        native.write_text(_message("user", "safe") + "\n")
    finally:
        os.umask(previous)

    result = CodexNativeTailer().tail(trial, last_step_id=0)

    assert result.projection.steps[0]["message"] == "safe"
    assert native.stat().st_mode & 0o022 == 0
    assert all(
        path.stat().st_mode & 0o020 for path in (trial, trial / "agent", native.parent)
    )


def test_only_selected_native_file_is_permission_tightened(tmp_path: Path) -> None:
    previous = os.umask(0o002)
    try:
        trial, older = _native_trial(tmp_path)
        older.write_text(_message("user", "older") + "\n")
        newer = older.parent / "zz.jsonl"
        newer.write_text(_message("user", "newer") + "\n")
    finally:
        os.umask(previous)

    result = CodexNativeTailer().tail(trial, last_step_id=0)

    assert result.projection.steps[0]["message"] == "newer"
    assert older.stat().st_mode & 0o020
    assert newer.stat().st_mode & 0o022 == 0


def test_unrelated_symlinks_are_ignored(tmp_path: Path) -> None:
    trial, native = _native_trial(tmp_path)
    native.write_text(_message("user", "inside") + "\n")
    outside = tmp_path / "outside"
    outside.write_text("secret")
    (native.parent / "editor.lock").symlink_to(outside)
    (native.parent / "ignored.jsonl").symlink_to(outside)

    result = CodexNativeTailer().tail(trial, last_step_id=0)

    assert [step["message"] for step in result.projection.steps] == ["inside"]


def test_dense_log_advances_in_event_bounded_polls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trial, native = _native_trial(tmp_path)
    native.write_text("\n".join(_message("user", str(i)) for i in range(5)) + "\n")
    monkeypatch.setattr(native_tail_module, "MAX_EVENTS_PER_POLL", 2)
    tailer = CodexNativeTailer()

    first = tailer.tail(trial, last_step_id=0)
    second = tailer.tail(trial, last_step_id=2)
    third = tailer.tail(trial, last_step_id=4)

    assert [step["message"] for step in first.projection.steps] == ["0", "1"]
    assert [step["message"] for step in second.projection.steps] == ["2", "3"]
    assert [step["message"] for step in third.projection.steps] == ["4"]


def test_checkpoint_reads_are_bounded_per_poll(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trial, native = _native_trial(tmp_path)
    native.write_text(
        "\n".join(_message("user", str(index)) for index in range(100)) + "\n"
    )
    original = native_tail_module._read_checkpoint
    calls = 0

    def tracking_checkpoint(descriptor: int, offset: int) -> str:
        nonlocal calls
        calls += 1
        return original(descriptor, offset)

    monkeypatch.setattr(native_tail_module, "_read_checkpoint", tracking_checkpoint)

    result = CodexNativeTailer().tail(trial, last_step_id=0)

    assert len(result.projection.steps) == 100
    assert calls <= 4


def test_wide_traversal_keeps_descriptor_use_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trial = tmp_path / "task__trial"
    sessions = trial / "agent" / "sessions"
    sessions.mkdir(parents=True)
    for index in range(64):
        directory = sessions / f"{index:03d}"
        directory.mkdir()
        (directory / "rollout.jsonl").write_text(_message("user", str(index)) + "\n")
    original_open = native_tail_module._open_at
    original_close = os.close
    opened: set[int] = set()
    peak = 0

    def tracking_open(name: str, flags: int, *, dir_fd: int) -> int:
        nonlocal peak
        descriptor = original_open(name, flags, dir_fd=dir_fd)
        opened.add(descriptor)
        peak = max(peak, len(opened))
        return descriptor

    def tracking_close(descriptor: int) -> None:
        opened.discard(descriptor)
        original_close(descriptor)

    monkeypatch.setattr(native_tail_module, "_open_at", tracking_open)
    monkeypatch.setattr(os, "close", tracking_close)

    result = CodexNativeTailer().tail(trial, last_step_id=0)

    assert result.projection.steps[0]["message"] == "63"
    assert peak <= native_tail_module.MAX_NATIVE_DEPTH + 4
    assert opened == set()


def test_disappearing_candidate_does_not_sink_a_stable_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trial, stable = _native_trial(tmp_path)
    stable.write_text(_message("user", "stable") + "\n")
    transient = stable.parent / "later.jsonl"
    transient.write_text(_message("user", "gone") + "\n")
    original_open = native_tail_module._open_at

    def disappear_before_open(name: str, flags: int, *, dir_fd: int) -> int:
        if name == transient.name and transient.exists():
            transient.unlink()
        return original_open(name, flags, dir_fd=dir_fd)

    monkeypatch.setattr(native_tail_module, "_open_at", disappear_before_open)

    result = CodexNativeTailer().tail(trial, last_step_id=0)

    assert result.projection.steps[0]["message"] == "stable"


def test_candidate_is_inspected_before_previous_selection_is_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trial, older = _native_trial(tmp_path)
    older.write_text(_message("user", "older") + "\n")
    newer = older.parent / "zz.jsonl"
    newer.write_text(_message("user", "newer") + "\n")
    original_open = native_tail_module._open_at
    original_fstat = os.fstat
    original_close = os.close
    original_scandir = os.scandir
    names: dict[int, str] = {}
    events: list[str] = []

    @contextmanager
    def older_first_scandir(path):
        with original_scandir(path) as entries:
            yield iter(sorted(entries, key=lambda entry: entry.name))

    def track_open(name: str, flags: int, *, dir_fd: int) -> int:
        descriptor = original_open(name, flags, dir_fd=dir_fd)
        names[descriptor] = name
        return descriptor

    def fail_new_fstat(descriptor: int):
        if names.get(descriptor) == newer.name:
            events.append("fstat:newer")
            raise OSError("simulated inspection failure")
        return original_fstat(descriptor)

    def track_close(descriptor: int) -> None:
        if names.get(descriptor) == older.name:
            events.append("close:older")
        original_close(descriptor)

    monkeypatch.setattr(os, "scandir", older_first_scandir)
    monkeypatch.setattr(os, "supports_fd", os.supports_fd | {older_first_scandir})
    monkeypatch.setattr(native_tail_module, "_open_at", track_open)
    monkeypatch.setattr(os, "fstat", fail_new_fstat)
    monkeypatch.setattr(os, "close", track_close)

    with pytest.raises(TailLimitError, match="read safely"):
        CodexNativeTailer().tail(trial, last_step_id=0)
    assert events.index("fstat:newer") < events.index("close:older")


def test_native_rewrite_during_pread_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trial, native = _native_trial(tmp_path)
    original_payload = _message("user", "inside") + "\n"
    replacement = _message("user", "secret") + "\n"
    assert len(original_payload) == len(replacement)
    native.write_text(original_payload)
    original_pread = os.pread
    replaced = False

    def replace_during_read(descriptor: int, length: int, offset: int) -> bytes:
        nonlocal replaced
        payload = original_pread(descriptor, length, offset)
        if offset == 0 and length == len(original_payload.encode()) and not replaced:
            replaced = True
            native.write_text(replacement)
        return payload

    monkeypatch.setattr(os, "pread", replace_during_read)

    with pytest.raises(TailLimitError, match="changed while being read"):
        CodexNativeTailer().tail(trial, last_step_id=0)


def test_complete_malformed_line_fails_but_partial_line_waits(tmp_path: Path) -> None:
    trial, native = _native_trial(tmp_path)
    native.write_text('{"type":"response_item"')
    tailer = CodexNativeTailer()

    partial = tailer.tail(trial, last_step_id=0)
    assert partial.projection.steps == []
    assert partial.cursor is not None and partial.cursor.offset == 0

    with native.open("a") as stream:
        stream.write(" definitely-not-json}\n")
    with pytest.raises(TailLimitError, match="malformed JSON"):
        tailer.tail(trial, last_step_id=0)
    assert tailer.active_tail_count == 0


def test_descriptor_traversal_rejects_directory_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trial = tmp_path / "task__trial"
    sessions = trial / "agent" / "sessions"
    queued = sessions / "queued"
    queued.mkdir(parents=True)
    (queued / "inside.jsonl").write_text(_message("user", "inside") + "\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "escape.jsonl").write_text(_message("user", "secret") + "\n")
    original_open = native_tail_module._open_at
    swapped = False

    def swap_before_open(name: str, flags: int, *, dir_fd: int) -> int:
        nonlocal swapped
        if name == "queued" and not swapped:
            swapped = True
            queued.rename(sessions / "original-queued")
            queued.symlink_to(outside, target_is_directory=True)
        return original_open(name, flags, dir_fd=dir_fd)

    monkeypatch.setattr(native_tail_module, "_open_at", swap_before_open)

    with pytest.raises(TailLimitError, match="read safely"):
        CodexNativeTailer().tail(trial, last_step_id=0)
    assert swapped


def test_native_hardlink_added_during_read_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trial, native = _native_trial(tmp_path)
    native.write_text(_message("user", "inside") + "\n")
    original_pread = os.pread
    linked = False

    def link_during_read(descriptor: int, length: int, offset: int) -> bytes:
        nonlocal linked
        payload = original_pread(descriptor, length, offset)
        if offset == 0 and not linked:
            linked = True
            os.link(native, tmp_path / "outside-hardlink.jsonl")
        return payload

    monkeypatch.setattr(os, "pread", link_during_read)

    with pytest.raises(TailLimitError, match="safe regular file"):
        CodexNativeTailer().tail(trial, last_step_id=0)
    assert linked


def test_native_source_over_the_stream_budget_pauses_and_traversal_is_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source past the stream budget pauses its live view; traversal stays bounded."""
    trial, native = _native_trial(tmp_path)
    native.write_bytes(b"x" * 11)
    monkeypatch.setattr(native_tail_module, "MAX_SOURCE_BYTES", 10)
    with pytest.raises(TailLimitError, match="live view paused"):
        CodexNativeTailer().tail(trial, last_step_id=0)

    monkeypatch.setattr(native_tail_module, "MAX_SOURCE_BYTES", 1024)
    monkeypatch.setattr(native_tail_module, "MAX_NATIVE_ENTRIES", 2)
    native.write_text(_message("user", "inside") + "\n")
    (native.parent / "one.txt").write_text("one")
    (native.parent / "two.txt").write_text("two")
    with pytest.raises(TailLimitError, match="entry limit"):
        CodexNativeTailer().tail(trial, last_step_id=0)


def test_unexpected_projection_failure_evicts_speculative_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trial, native = _native_trial(tmp_path)
    native.write_text(
        _message("user", "must survive", timestamp="t1")
        + "\n"
        + _event("boom", {})
        + "\n"
    )
    original_feed = native_tail_module.IncrementalCodexProjector.feed_line
    failed = False

    def fail_once(projector, line: str, *, strict: bool = False):
        nonlocal failed
        if '"type":"boom"' in line and not failed:
            failed = True
            raise RecursionError("hostile nested input")
        return original_feed(projector, line, strict=strict)

    monkeypatch.setattr(
        native_tail_module.IncrementalCodexProjector, "feed_line", fail_once
    )
    tailer = CodexNativeTailer()

    with pytest.raises(TailLimitError, match="projection failed"):
        tailer.tail(trial, last_step_id=0)
    retried = tailer.tail(trial, last_step_id=0)

    assert retried.projection.steps == [
        {
            "step_id": 1,
            "timestamp": "t1",
            "source": "user",
            "message": "must survive",
        }
    ]
    assert retried.cursor is not None and retried.cursor.event_count == 2


def _raw_trial(
    tmp_path: Path, name: str = "task__trial", *, agent: str = RAW_AGENT
) -> tuple[Path, Path]:
    trial = tmp_path / name
    (trial / "agent").mkdir(parents=True)
    return trial, trial / "agent" / f"{agent}.txt"


def _raw_step(step_id: int, message: str) -> dict:
    return {
        "step_id": step_id,
        "timestamp": ANY,  # the arrival stamp (PR 420 r5)
        "source": "agent",
        "message": message,
    }


def test_raw_transcript_absent_is_a_live_stream_with_no_steps(tmp_path: Path) -> None:
    trial, transcript = _raw_trial(tmp_path)
    assert not transcript.exists()

    result = RawTextNativeTailer().tail(trial, last_step_id=0, agent_name=RAW_AGENT)

    assert result.projection.steps == []
    assert result.cursor is None
    assert result.projection.agent == {
        "name": RAW_AGENT,
        "version": None,
        "model_name": None,
        "extra": {},
    }
    assert result.source_exhausted
    assert not NativeTailResult(result.projection, None).source_exhausted


def test_codex_log_absent_is_an_exhausted_source(tmp_path: Path) -> None:
    trial, native = _native_trial(tmp_path)
    assert not native.exists()

    result = CodexNativeTailer().tail(trial, last_step_id=0)

    assert result.projection.steps == []
    assert result.cursor is None
    assert result.source_exhausted


def test_raw_growth_emits_only_appended_text_with_advancing_step_ids(
    tmp_path: Path,
) -> None:
    trial, transcript = _raw_trial(tmp_path)
    transcript.write_text("first ")
    tailer = RawTextNativeTailer()

    first = tailer.tail(trial, last_step_id=0, agent_name=RAW_AGENT)
    assert first.projection.steps == [_raw_step(1, "first ")]
    assert first.cursor is not None and first.cursor.offset == 6

    with transcript.open("a") as stream:
        stream.write("second ")
    second = tailer.tail(trial, last_step_id=1, agent_name=RAW_AGENT)
    assert second.projection.steps == [_raw_step(2, "second ")]

    with transcript.open("a") as stream:
        stream.write("third")
    third = tailer.tail(trial, last_step_id=2, agent_name=RAW_AGENT)
    assert third.projection.steps == [_raw_step(3, "third")]
    assert third.cursor is not None
    assert third.cursor.offset == len("first second third")
    assert third.cursor.event_count == 3
    assert third.cursor.source == f"agent/{RAW_AGENT}.txt"

    idle = tailer.tail(trial, last_step_id=3, agent_name=RAW_AGENT)
    assert idle.projection.steps == []
    assert idle.cursor == third.cursor


def test_raw_restart_resumes_from_durable_batch_without_replay(tmp_path: Path) -> None:
    trial, transcript = _raw_trial(tmp_path)
    transcript.write_text("already published")
    published = RawTextNativeTailer().tail(trial, last_step_id=0, agent_name=RAW_AGENT)
    assert published.cursor is not None
    append_step_batch(
        trial,
        LiveStepBatch(
            cursor=published.cursor,
            steps=published.projection.steps,
            last_step_id=1,
        ),
    )
    with transcript.open("a") as stream:
        stream.write(" and more")

    resumed = RawTextNativeTailer().tail(trial, last_step_id=1, agent_name=RAW_AGENT)

    assert resumed.projection.steps == [_raw_step(2, " and more")]
    assert resumed.cursor is not None
    assert resumed.cursor.offset == len("already published and more")
    assert resumed.cursor.event_count == 2


def test_raw_restart_without_a_durable_cursor_never_replays(tmp_path: Path) -> None:
    trial, transcript = _raw_trial(tmp_path)
    transcript.write_text("already published")

    with pytest.raises(TailLimitError, match="durable native cursor"):
        RawTextNativeTailer().tail(trial, last_step_id=1, agent_name=RAW_AGENT)


def _goose_message(msg_id: str, role: str, content: list[dict]) -> str:
    return json.dumps(
        {
            "type": "message",
            "message": {"id": msg_id, "role": role, "content": content},
        },
        separators=(",", ":"),
    )


def test_goose_agent_gets_the_registered_projector_not_the_raw_floor(
    tmp_path: Path,
) -> None:
    """`agent/goose.txt` is read structured (181), unlike an unregistered agent."""
    trial, transcript = _raw_trial(tmp_path, agent="goose")
    transcript.write_text(
        _goose_message("id-1", "assistant", [{"type": "text", "text": "hi"}]) + "\n"
    )

    result = RawTextNativeTailer().tail(trial, last_step_id=0, agent_name="goose")

    assert result.projection.agent["name"] == "goose"
    # Nothing flushes yet -- the projector is folding, not raw-echoing lines.
    assert result.projection.steps == []


def test_claude_code_agent_gets_the_registered_projector_not_the_raw_floor(
    tmp_path: Path,
) -> None:
    trial, transcript = _raw_trial(tmp_path, agent="claude-code")
    init = json.dumps(
        {
            "type": "system",
            "subtype": "init",
            "model": "claude-haiku-4-5-20251001",
            "claude_code_version": "2.1.190",
        }
    )
    transcript.write_text(init + "\n")

    result = RawTextNativeTailer().tail(trial, last_step_id=0, agent_name="claude-code")

    assert result.projection.agent["name"] == "claude-code"
    assert result.projection.agent["model_name"] == "claude-haiku-4-5-20251001"
    assert result.projection.steps == []  # init is bookkeeping, not a raw echo


def test_goose_final_record_without_a_trailing_newline_is_consumed_at_eof(
    tmp_path: Path,
) -> None:
    """A complete last JSONL record with no newline is folded once the file is
    exhausted (PR 243, Codex); a truncated record still waits."""
    trial, transcript = _raw_trial(tmp_path, agent="goose")
    opener = _goose_message("id-1", "assistant", [{"type": "text", "text": "one"}])
    closer = _goose_message("id-2", "assistant", [{"type": "text", "text": "two"}])
    transcript.write_text(opener + "\n" + closer[:-4])
    tailer = RawTextNativeTailer()

    waiting = tailer.tail(trial, last_step_id=0, agent_name="goose")
    assert waiting.projection.steps == []
    assert not waiting.source_exhausted

    with transcript.open("a") as stream:
        stream.write(closer[-4:])
    result = tailer.tail(trial, last_step_id=0, agent_name="goose")

    assert [s["message"] for s in result.projection.steps] == ["one"]
    assert result.source_exhausted  # every byte consumed; id-2 stays pending


def test_goose_final_banner_without_a_newline_is_consumed_but_a_json_prefix_waits(
    tmp_path: Path,
) -> None:
    """A trailing banner can never be a record in flight, so it commits at EOF;
    a trailing `{` prefix is a record being written and still waits (PR 243)."""
    trial, transcript = _raw_trial(tmp_path, agent="goose")
    transcript.write_text("starting session | provider: openrouter\ngoose is ready")
    tailer = RawTextNativeTailer()

    result = tailer.tail(trial, last_step_id=0, agent_name="goose")
    assert [s["message"] for s in result.projection.steps] == [
        "starting session | provider: openrouter",
        "goose is ready",
    ]
    assert result.source_exhausted

    with transcript.open("a") as stream:
        stream.write('\n{"type":"message","message":{"id":"id-9"')
    waiting = tailer.tail(trial, last_step_id=2, agent_name="goose")
    assert waiting.projection.steps == []
    assert not waiting.source_exhausted


def test_goose_source_exhausted_even_with_a_still_open_final_turn(
    tmp_path: Path,
) -> None:
    """A pending final turn must not block the verifier-stdout handoff (181):
    `source_exhausted` tracks bytes read, not steps committed."""
    trial, transcript = _raw_trial(tmp_path, agent="goose")
    transcript.write_text(
        _goose_message("id-1", "assistant", [{"type": "text", "text": "still going"}])
        + "\n"
    )

    result = RawTextNativeTailer().tail(trial, last_step_id=0, agent_name="goose")

    assert result.projection.steps == []
    assert result.source_exhausted


def test_raw_partial_utf8_sequence_waits_for_its_remaining_bytes(
    tmp_path: Path,
) -> None:
    trial, transcript = _raw_trial(tmp_path)
    encoded = "café".encode()
    transcript.write_bytes(encoded[:-1])
    tailer = RawTextNativeTailer()

    truncated = tailer.tail(trial, last_step_id=0, agent_name=RAW_AGENT)
    assert truncated.projection.steps == [_raw_step(1, "caf")]
    assert truncated.cursor is not None
    assert truncated.cursor.offset == len(encoded) - 2

    with transcript.open("ab") as stream:
        stream.write(encoded[-1:])
    completed = tailer.tail(trial, last_step_id=1, agent_name=RAW_AGENT)

    assert completed.projection.steps == [_raw_step(2, "é")]
    assert completed.cursor is not None
    assert completed.cursor.offset == len(encoded)


def test_raw_transcript_advances_in_byte_bounded_polls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trial, transcript = _raw_trial(tmp_path)
    transcript.write_text("abcdefgh")
    monkeypatch.setattr(native_tail_module, "MAX_RAW_BYTES_PER_POLL", 4)
    tailer = RawTextNativeTailer()

    assert tailer.tail(
        trial, last_step_id=0, agent_name=RAW_AGENT
    ).projection.steps == [_raw_step(1, "abcd")]
    assert tailer.tail(
        trial, last_step_id=1, agent_name=RAW_AGENT
    ).projection.steps == [_raw_step(2, "efgh")]


def test_raw_transcript_enforces_source_size_and_active_tail_bounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A raw log past the source budget pauses the view, and active tails stay
    bounded."""
    first_trial, first_transcript = _raw_trial(tmp_path, "first__trial")
    first_transcript.write_bytes(b"x" * 11)
    monkeypatch.setattr(native_tail_module, "MAX_SOURCE_BYTES", 10)
    with pytest.raises(TailLimitError, match="live view paused"):
        RawTextNativeTailer().tail(first_trial, last_step_id=0, agent_name=RAW_AGENT)

    monkeypatch.setattr(native_tail_module, "MAX_SOURCE_BYTES", 64 * 1024 * 1024)
    monkeypatch.setattr(native_tail_module, "MAX_ACTIVE_TAILS", 1)
    tailer = RawTextNativeTailer()
    tailer.tail(first_trial, last_step_id=0, agent_name=RAW_AGENT)
    second_trial, second_transcript = _raw_trial(tmp_path, "second__trial")
    second_transcript.write_text("second")
    with pytest.raises(TailLimitError, match="active native tail limit"):
        tailer.tail(second_trial, last_step_id=0, agent_name=RAW_AGENT)

    tailer.evict(first_trial)
    assert tailer.active_tail_count == 0
    assert tailer.tail(
        second_trial, last_step_id=0, agent_name=RAW_AGENT
    ).projection.steps


def test_a_huge_native_line_and_raw_message_are_carried_whole_across_polls(
    tmp_path: Path,
) -> None:
    """A 3 MiB codex message spans several 1 MiB polls and arrives as one step."""
    big = "x" * (3 * 1024 * 1024)
    trial, native = _native_trial(tmp_path)
    native.write_text(_message("user", big) + "\n")
    tailer = CodexNativeTailer()
    steps: list[dict] = []
    for _ in range(6):
        steps += tailer.tail(trial, last_step_id=len(steps)).projection.steps
    assert [step["message"] for step in steps] == [big]

    raw_trial, transcript = _raw_trial(tmp_path, "raw__trial")
    transcript.write_text("y" * (3 * 1024 * 1024))
    raw = RawTextNativeTailer()
    text = ""
    for _ in range(16):
        steps = raw.tail(
            raw_trial, last_step_id=text.count("\x00"), agent_name=RAW_AGENT
        ).projection.steps
        text += "".join(step["message"] for step in steps) + "\x00" * len(steps)
    assert text.replace("\x00", "") == "y" * (3 * 1024 * 1024)


@pytest.mark.parametrize(
    "unsafe", ["..", "../outside", "nested/name", ".hidden", "", "a" * 65]
)
def test_raw_transcript_refuses_unsafe_agent_names(tmp_path: Path, unsafe: str) -> None:
    trial, _transcript = _raw_trial(tmp_path)

    with pytest.raises(TailLimitError, match="agent transcript name is unsafe"):
        RawTextNativeTailer().tail(trial, last_step_id=0, agent_name=unsafe)


@pytest.mark.parametrize("unsafe", ["symlink", "hardlink", "fifo"])
def test_raw_transcript_refuses_unsafe_file_types_and_links(
    tmp_path: Path, unsafe: str
) -> None:
    trial, transcript = _raw_trial(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("outside-secret")
    if unsafe == "symlink":
        transcript.symlink_to(outside)
    elif unsafe == "hardlink":
        os.link(outside, transcript)
    else:
        os.mkfifo(transcript)

    with pytest.raises(TailLimitError, match="safe regular file|cannot be read safely"):
        RawTextNativeTailer().tail(trial, last_step_id=0, agent_name=RAW_AGENT)


def test_raw_in_place_rewrite_of_committed_history_fails_closed(
    tmp_path: Path,
) -> None:
    trial, transcript = _raw_trial(tmp_path)
    transcript.write_text("before")
    tailer = RawTextNativeTailer()
    assert tailer.tail(trial, last_step_id=0, agent_name=RAW_AGENT).projection.steps
    transcript.write_text("secret")

    with pytest.raises(TailLimitError, match="history changed"):
        tailer.tail(trial, last_step_id=1, agent_name=RAW_AGENT)


def test_raw_rotation_resets_source_state_without_reusing_step_ids(
    tmp_path: Path,
) -> None:
    trial, transcript = _raw_trial(tmp_path)
    transcript.write_text("before")
    tailer = RawTextNativeTailer()
    assert tailer.tail(
        trial, last_step_id=0, agent_name=RAW_AGENT
    ).projection.steps == [_raw_step(1, "before")]

    replacement = transcript.with_suffix(".new")
    replacement.write_text("after")
    replacement.replace(transcript)
    rotated = tailer.tail(trial, last_step_id=1, agent_name=RAW_AGENT)

    assert rotated.projection.steps == [_raw_step(2, "after")]


def test_tail_reads_the_log_file_the_row_names(tmp_path: Path) -> None:
    """cline-cli writes `agent/cline.txt`; the tail opens that, not cline-cli.txt."""
    trial = tmp_path / "task__trial"
    (trial / "agent").mkdir(parents=True)
    line = (FIXTURES / "cline-cli-stream.jsonl").read_text().splitlines()[0]
    (trial / "agent" / "cline.txt").write_text(line + "\n")
    result = RawTextNativeTailer().tail(trial, last_step_id=0, agent_name="cline-cli")
    assert result.cursor is not None
    assert result.cursor.source == "agent/cline.txt"


def test_a_usage_only_record_holds_the_cursor_until_the_file_is_exhausted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A usage with no step yet keeps the cursor before its record while input is still
    unread; at the end of the file it gets its step, and a restart re-derives it."""
    trial = tmp_path / "task__trial"
    (trial / "agent").mkdir(parents=True)
    usage_line = next(
        line
        for line in (FIXTURES / "cline-cli-stream.jsonl").read_text().splitlines()
        if '"type":"usage"' in line
    )

    def record(event: dict) -> str:
        """One cline log line in the agent_event envelope."""
        return json.dumps({"ts": "t", "type": "agent_event", "event": event}) + "\n"

    head = record(
        {"type": "content_end", "contentType": "text", "text": "hi"}
    ) + record({"type": "iteration_end", "iteration": 1})
    log = trial / "agent" / "cline.txt"
    log.write_text(head + usage_line + "\n__CLINE_EXIT=0\n")
    head_bytes = len(head.encode())
    monkeypatch.setattr(
        native_tail_module,
        "MAX_RAW_BYTES_PER_POLL",
        head_bytes + len(usage_line.encode()) + 1,
    )

    tailer = RawTextNativeTailer()
    first = tailer.tail(trial, last_step_id=0, agent_name="cline-cli")
    assert [s["message"] for s in first.projection.steps] == ["hi"]
    assert first.cursor is not None and first.cursor.offset == head_bytes
    assert first.has_unread_input
    append_step_batch(
        trial,
        LiveStepBatch(
            cursor=first.cursor, steps=first.projection.steps, last_step_id=1
        ),
    )

    monkeypatch.setattr(native_tail_module, "MAX_RAW_BYTES_PER_POLL", 1 << 20)
    for resumed in (tailer, RawTextNativeTailer()):
        result = resumed.tail(trial, last_step_id=1, agent_name="cline-cli")
        assert [(s["step_id"], s["message"]) for s in result.projection.steps] == [
            (2, ""),
            (3, "__CLINE_EXIT=0"),
        ]
        assert result.projection.steps[0]["metrics"]["total_tokens"] == 3_300
        assert result.cursor is not None
        assert result.cursor.offset == log.stat().st_size
        assert not result.has_unread_input


def test_a_cline_tail_restarted_before_its_run_result_counts_the_run_once(
    tmp_path: Path,
) -> None:
    """A restart restores only the published token total, and the closing `run_result`
    is the sum of the usage events already published: it adds no token and no step."""
    lines = (FIXTURES / "cline-cli-stream.jsonl").read_text().splitlines()
    cut = max(i for i, line in enumerate(lines) if '"iteration_end"' in line) + 1
    trial, log = _raw_trial(tmp_path, agent="cline")
    log.write_text("\n".join(lines[:cut]) + "\n")
    published = RawTextNativeTailer().tail(
        trial, last_step_id=0, agent_name="cline-cli"
    )
    assert published.projection.total_tokens == 33_714
    assert published.cursor is not None
    last_step_id = len(published.projection.steps)
    append_step_batch(
        trial,
        LiveStepBatch(
            cursor=published.cursor,
            steps=published.projection.steps,
            last_step_id=last_step_id,
            total_tokens=published.projection.total_tokens,
        ),
    )
    with log.open("a") as stream:
        stream.write("\n".join(lines[cut:]) + "\n")

    resumed = RawTextNativeTailer().tail(
        trial, last_step_id=last_step_id, agent_name="cline-cli"
    )

    assert resumed.projection.total_tokens == 33_714
    assert not [s for s in resumed.projection.steps if s.get("metrics")]


_Case = tuple[str, str, str, str, int, list[int]]


def _usage_beyond_the_cursor_cases() -> dict[str, _Case]:
    """Logs whose bounded first poll ends right after a usage the cursor has not passed:
    agent, lines before, its record, lines after, its tokens and metered step totals."""
    kimi = (FIXTURES / "kimi-cli-stream.jsonl").read_text().splitlines(keepends=True)
    cline = (FIXTURES / "cline-cli-stream.jsonl").read_text().splitlines(keepends=True)
    cline_usage = next(line for line in cline if '"type":"usage"' in line)
    return {
        "kimi-usage-only": ("kimi-cli", kimi[1], kimi[73], kimi[75], 11_944, [11_944]),
        "kimi-turn-then-usage": (
            "kimi-cli",
            kimi[1],
            kimi[2] + kimi[73],
            kimi[75],
            11_944,
            [11_944],
        ),
        # The total counts both usages; the step keeps the later one.
        "kimi-two-usages-in-a-turn": (
            "kimi-cli",
            kimi[1],
            kimi[2] + kimi[73] + kimi[73],
            kimi[75],
            23_888,
            [11_944],
        ),
        "cline-usage-only": (
            "cline-cli",
            cline[0],
            cline_usage,
            cline[-1],
            3_300,
            [3_300],
        ),
    }


_USAGE_BEYOND_THE_CURSOR = _usage_beyond_the_cursor_cases()


@pytest.mark.parametrize(
    "case", _USAGE_BEYOND_THE_CURSOR.values(), ids=list(_USAGE_BEYOND_THE_CURSOR)
)
def test_a_restart_counts_a_usage_its_cursor_replays_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: _Case,
) -> None:
    """A poll can end right after a usage its cursor has not passed; the total saved
    with that cursor leaves it out, so the restart that replays it counts it once."""
    agent, head, record, rest, tokens, steps = case
    trial, log = _raw_trial(tmp_path, agent=agent_log_name(agent).removesuffix(".txt"))
    log.write_text(head + record + rest)
    monkeypatch.setattr(
        native_tail_module, "MAX_RAW_BYTES_PER_POLL", len((head + record).encode())
    )
    first = RawTextNativeTailer().tail(trial, last_step_id=0, agent_name=agent)
    assert first.has_unread_input
    assert first.cursor is not None and first.cursor.offset == len(head.encode())
    last_step_id = (
        first.projection.steps[-1]["step_id"] if first.projection.steps else 0
    )
    append_step_batch(
        trial,
        LiveStepBatch(
            cursor=first.cursor,
            steps=first.projection.steps,
            last_step_id=last_step_id,
            total_tokens=first.projection.total_tokens,
        ),
    )
    monkeypatch.setattr(native_tail_module, "MAX_RAW_BYTES_PER_POLL", 1 << 20)

    resumed = RawTextNativeTailer().tail(
        trial, last_step_id=last_step_id, agent_name=agent
    )

    assert resumed.projection.total_tokens == tokens
    assert first.projection.total_tokens == 0  # the saved total omits the usage
    metered = [
        s["metrics"]["total_tokens"] for s in resumed.projection.steps if "metrics" in s
    ]
    assert metered == steps


_HeldCase = tuple[str, str, str, str, str, tuple[int, int, int]]


def _held_behind_a_saved_total_cases() -> dict[str, _HeldCase]:
    """Logs of three usages, two flushed and one held: agent, the lines of each part,
    the line that flushes the third, and the three token counts."""
    kimi = (FIXTURES / "kimi-cli-stream.jsonl").read_text().splitlines(keepends=True)
    cline = (FIXTURES / "cline-cli-stream.jsonl").read_text().splitlines(keepends=True)
    return {
        "kimi-cli": (
            "kimi-cli",
            kimi[1] + kimi[2] + kimi[73] + kimi[75],
            kimi[94] + kimi[96],
            kimi[188],
            kimi[189],
            (11_944, 12_017, 12_203),
        ),
        "cline-cli": (
            "cline-cli",
            cline[0] + cline[76] + cline[95],
            cline[116] + cline[138],
            cline[253],
            cline[270],
            (3_300, 6_578, 7_274),
        ),
    }


_HELD_BEHIND_A_SAVED_TOTAL = _held_behind_a_saved_total_cases()


def _save_poll(trial: Path, polled: NativeTailResult, last_step_id: int) -> None:
    """Persist a poll as the publisher does: its cursor, steps and committed total."""
    assert polled.cursor is not None
    append_step_batch(
        trial,
        LiveStepBatch(
            cursor=polled.cursor,
            steps=polled.projection.steps,
            last_step_id=last_step_id,
            total_tokens=polled.projection.total_tokens,
        ),
    )


def _metered(polled: NativeTailResult) -> list[int]:
    """The token totals the poll's steps carry."""
    return [
        s["metrics"]["total_tokens"] for s in polled.projection.steps if "metrics" in s
    ]


@pytest.mark.parametrize(
    "case",
    _HELD_BEHIND_A_SAVED_TOTAL.values(),
    ids=list(_HELD_BEHIND_A_SAVED_TOTAL),
)
def test_a_saved_total_survives_a_poll_that_holds_the_next_usage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: _HeldCase,
) -> None:
    """A poll that restores a saved total, flushes a usage and holds the next one saves
    only the flushed total; the restart counts the held usage once."""
    agent, first_lines, second_lines, held, after, (u1, u2, u3) = case
    trial, log = _raw_trial(tmp_path, agent=agent_log_name(agent).removesuffix(".txt"))
    log.write_text(first_lines + second_lines + held + after)

    def poll(upto: str, last_step_id: int, start: int = 0) -> NativeTailResult:
        """Poll through the end of *upto*, the saved cursor being at byte *start*."""
        limit = len(upto.encode()) - start
        monkeypatch.setattr(native_tail_module, "MAX_RAW_BYTES_PER_POLL", limit)
        return RawTextNativeTailer().tail(
            trial, last_step_id=last_step_id, agent_name=agent
        )

    first = poll(first_lines, 0)
    assert first.cursor is not None and _metered(first) == [u1]
    _save_poll(trial, first, last_step_id=1)

    second = poll(first_lines + second_lines + held, 1, start=first.cursor.offset)
    assert second.has_unread_input and _metered(second) == [u2]
    _save_poll(trial, second, last_step_id=2)
    saved = read_latest_step_batch(trial)
    assert saved is not None and saved.total_tokens == u1 + u2  # not the held u3

    resumed = poll(first_lines + second_lines + held + after, 2)

    assert resumed.projection.total_tokens == u1 + u2 + u3
    assert _metered(resumed) == [u3]


def test_a_poll_ending_after_a_cline_usage_keeps_it_with_the_call_that_follows(
    tmp_path: Path,
) -> None:
    """Cline writes an iteration's usage before its reasoning and call; a poll ending
    between them still puts the usage on that call's step, as the stored fold does."""
    lines = (FIXTURES / "cline-cli-stream.jsonl").read_text().splitlines()
    cut = next(i for i, line in enumerate(lines) if '"type":"usage"' in line) + 1
    trial, log = _raw_trial(tmp_path, agent="cline")
    log.write_text("\n".join(lines[:cut]) + "\n")
    tailer = RawTextNativeTailer()
    first = tailer.tail(trial, last_step_id=0, agent_name="cline-cli")
    last_step_id = len(first.projection.steps)
    _save_poll(trial, first, last_step_id)
    with log.open("a") as stream:
        stream.write("\n".join(lines[cut:]) + "\n")
    rest = tailer.tail(trial, last_step_id=last_step_id, agent_name="cline-cli")
    steps = first.projection.steps + rest.projection.steps

    usage_only = [
        s
        for s in steps
        if s.get("metrics")
        and not (s["message"] or s.get("reasoning_content") or s.get("tool_calls"))
    ]
    usage = json.loads(lines[cut - 1])["event"]
    first_call = next(s for s in steps if s.get("tool_calls"))
    assert usage_only == []
    assert first_call["metrics"]["total_tokens"] == (
        usage["inputTokens"] + usage["outputTokens"]
    )


def test_a_held_cline_usage_waits_for_its_call_until_a_final_poll(
    tmp_path: Path,
) -> None:
    """A poll that reads no new line keeps holding a usage for the call that follows;
    only a final poll, made once the agent phase is over, gives the usage its step."""
    lines = (FIXTURES / "cline-cli-stream.jsonl").read_text().splitlines()
    cut = next(i for i, line in enumerate(lines) if '"type":"usage"' in line) + 1
    usage = json.loads(lines[cut - 1])["event"]
    tokens = usage["inputTokens"] + usage["outputTokens"]
    trial, log = _raw_trial(tmp_path, agent="cline")
    log.write_text("\n".join(lines[:cut]) + "\n")
    tailer = RawTextNativeTailer()

    first = tailer.tail(trial, last_step_id=0, agent_name="cline-cli")
    quiet = tailer.tail(trial, last_step_id=0, agent_name="cline-cli")
    final = tailer.tail(trial, last_step_id=0, agent_name="cline-cli", final=True)

    assert first.projection.steps == quiet.projection.steps == []
    assert quiet.projection.total_tokens == 0
    assert [s["metrics"]["total_tokens"] for s in final.projection.steps] == [tokens]
    assert final.projection.total_tokens == tokens
    assert final.cursor is not None and final.cursor.offset == log.stat().st_size


def test_structured_tail_forwards_blank_lines_as_paragraph_breaks(
    tmp_path: Path,
) -> None:
    """A prose log's blank line is its paragraph boundary; the tail must hand it
    to the projector instead of skipping it (Codex, 417)."""
    trial, transcript = _raw_trial(tmp_path, agent="trae-agent")
    transcript.write_text("first paragraph\n\nsecond paragraph\n")

    result = RawTextNativeTailer().tail(trial, last_step_id=0, agent_name="trae-agent")

    assert [s["message"] for s in result.projection.steps] == [
        "first paragraph",
        "second paragraph",
    ]


def test_universal_restart_seeds_totals_from_the_published_batch(
    tmp_path: Path,
) -> None:
    """After a publisher restart the token count must continue from the durable
    batch, as the codex restore already does (Codex, 417)."""
    lines = (FIXTURES / "opencode-stream.jsonl").read_text().splitlines()
    finishes = [i for i, line in enumerate(lines) if '"step_finish"' in line]
    first_total, second_total = (
        json.loads(lines[i])["part"]["tokens"]["total"] for i in finishes[:2]
    )
    trial, transcript = _raw_trial(tmp_path, agent="opencode")
    transcript.write_text("\n".join(lines[: finishes[0] + 1]) + "\n")
    published = RawTextNativeTailer().tail(trial, last_step_id=0, agent_name="opencode")
    assert published.projection.total_tokens == first_total
    assert published.cursor is not None
    append_step_batch(
        trial,
        LiveStepBatch(
            cursor=published.cursor,
            steps=published.projection.steps,
            last_step_id=len(published.projection.steps),
            total_tokens=published.projection.total_tokens,
        ),
    )
    with transcript.open("a") as stream:
        stream.write("\n".join(lines[finishes[0] + 1 : finishes[1] + 1]) + "\n")

    resumed = RawTextNativeTailer().tail(
        trial, last_step_id=len(published.projection.steps), agent_name="opencode"
    )

    assert resumed.projection.total_tokens == first_total + second_total


def test_raw_tail_stamps_arrival_time_on_its_steps(tmp_path: Path) -> None:
    """The raw floor carries no timestamps either: its chunks get the moment
    the tail saw them, so adjacent chunks report their poll-to-poll duration
    (Codex, PR 420 r5)."""
    trial, transcript = _raw_trial(tmp_path)
    transcript.write_text("first ")
    before = datetime.now(UTC)

    result = RawTextNativeTailer().tail(trial, last_step_id=0, agent_name=RAW_AGENT)

    [step] = result.projection.steps
    assert step["message"] == "first "
    assert isinstance(step["timestamp"], str)
    assert before <= datetime.fromisoformat(step["timestamp"]) <= datetime.now(UTC)


def test_structured_tail_stamps_arrival_time_on_steps_without_one(
    tmp_path: Path,
) -> None:
    """Most CLI logs carry no timestamps; the console shows how long each step
    took from when the tail saw it (414 layer 4)."""
    trial, transcript = _raw_trial(tmp_path, agent="trae-agent")
    transcript.write_text("first paragraph\n\nsecond paragraph\n")
    before = datetime.now(UTC)

    result = RawTextNativeTailer().tail(trial, last_step_id=0, agent_name="trae-agent")

    stamps = [s["timestamp"] for s in result.projection.steps]
    assert len(stamps) == 2 and all(isinstance(t, str) for t in stamps)
    parsed = [datetime.fromisoformat(t) for t in stamps]
    assert all(before <= t <= datetime.now(UTC) for t in parsed)


def test_a_long_line_grows_its_carry_in_place_and_splits_once() -> None:
    """A poll with no newline extends the carried line without copying it."""
    carry = bytearray(b'{"type":"response_item","payload":"')
    for _ in range(100):
        lines, after = native_tail_module._complete_lines(carry, b"x" * 1024)
        assert lines == [] and after is carry
    lines, after = native_tail_module._complete_lines(carry, b'"}\n{"next"')
    assert [bytes(line)[-3:] for line in lines] == [b'x"}']
    assert after == b'{"next"'


def test_an_unterminated_record_is_not_parsed_until_it_can_be_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A JSON record still arriving has no closing brace yet, so it is not reparsed
    from byte zero each poll; one ending in `}` is checked once."""
    parses: list[int] = []
    real_loads = native_tail_module.json.loads

    def counting_loads(text: Any, **kwargs: Any) -> Any:
        """Record each parse, then parse."""
        parses.append(len(text))
        return real_loads(text, **kwargs)

    monkeypatch.setattr(native_tail_module.json, "loads", counting_loads)
    growing = bytearray(b'  {"type":"response_item","payload":"' + b"x" * 4096)
    assert native_tail_module._final_record_complete(growing) is False
    assert parses == []
    assert native_tail_module._final_record_complete(bytearray(b'{"a": 1}\n')) is True
    assert native_tail_module._final_record_complete(bytearray(b"banner text")) is True
    assert len(parses) == 1


def test_the_event_budget_scans_only_the_new_chunk() -> None:
    """The carried line holds no newline, so the budget scan never reads it."""

    class LengthOnly:
        """A carry that answers its length and refuses to be read."""

        def __len__(self) -> int:
            """The carried line's length."""
            return 50 * 1024 * 1024

    chunk = b"rest of the line\n" + b"{}\n" * 3
    assert native_tail_module._bounded_event_chunk(LengthOnly(), chunk) == chunk


def test_tail_follows_a_log_past_the_old_100000_event_limit(tmp_path: Path) -> None:
    """Polls of at most 10,000 events carry a 100,050-event log through to its end."""
    trial, native = _native_trial(tmp_path)
    count = 100_050
    native.write_text("".join(_message("user", f"m{i}") + "\n" for i in range(count)))
    tailer = CodexNativeTailer()
    messages: list[str] = []
    for _ in range(100):
        result = tailer.tail(trial, last_step_id=len(messages))
        messages.extend(step["message"] for step in result.projection.steps)
        if result.cursor is not None and result.cursor.event_count == count:
            break
    assert len(messages) == count
    assert messages[-1] == f"m{count - 1}"


#: A real grok 1.0.62 step log (job 15979071): `usage` lines 27, 35 and 57, `end` last.
GROK_STREAM = (FIXTURES / "grok-build-1.0.62-stream.txt").read_text().splitlines()


def test_a_grok_log_is_priced_with_the_tailer_estimator(tmp_path: Path) -> None:
    """The raw tailer hands its estimator to the projector, as the codex tailer does."""
    trial, transcript = _raw_trial(tmp_path, agent="grok-build")
    transcript.write_text("\n".join(GROK_STREAM[:-1]) + "\n")
    priced: list[dict] = []

    def estimate(_model: str | None, usage: dict) -> float:
        """Record what the tailer priced."""
        priced.append(usage)
        return 0.25

    result = RawTextNativeTailer(estimate_cost=estimate).tail(
        trial, last_step_id=0, agent_name="grok-build"
    )

    assert result.projection.estimated_cost_usd == 0.25
    assert result.projection.total_tokens is not None
    assert priced[-1]["total_tokens"] == result.projection.total_tokens > 0


def test_a_resumed_grok_tail_continues_the_published_total(tmp_path: Path) -> None:
    """After a restart, calls add to the published total until `end` replaces it."""
    trial, transcript = _raw_trial(tmp_path, agent="grok-build")
    transcript.write_text("\n".join(GROK_STREAM[:30]) + "\n")
    first = RawTextNativeTailer().tail(trial, last_step_id=0, agent_name="grok-build")
    assert first.cursor is not None and first.projection.total_tokens == 14_796
    append_step_batch(
        trial,
        LiveStepBatch(
            cursor=first.cursor,
            steps=first.projection.steps,
            last_step_id=first.projection.steps[-1]["step_id"],
            total_tokens=first.projection.total_tokens,
        ),
    )
    with transcript.open("a") as stream:
        stream.write("\n".join(GROK_STREAM[30:40]) + "\n")

    resumed = RawTextNativeTailer().tail(
        trial,
        last_step_id=first.projection.steps[-1]["step_id"],
        agent_name="grok-build",
    )

    assert resumed.projection.total_tokens == 14_796 + 21_421


def test_a_call_read_while_a_thought_waits_is_counted_once_after_restart(
    tmp_path: Path,
) -> None:
    """A `usage` line past the commit point is left out of the published total, so the
    restart that replays it counts it once."""
    trial, transcript = _raw_trial(tmp_path, agent="grok-build")
    transcript.write_text("\n".join(GROK_STREAM[:36]) + "\n")  # thought 33, usage 35
    first = RawTextNativeTailer().tail(trial, last_step_id=0, agent_name="grok-build")
    assert first.cursor is not None
    append_step_batch(
        trial,
        LiveStepBatch(
            cursor=first.cursor,
            steps=first.projection.steps,
            last_step_id=first.projection.steps[-1]["step_id"],
            total_tokens=first.projection.total_tokens,
        ),
    )
    with transcript.open("a") as stream:
        stream.write("\n".join(GROK_STREAM[36:41]) + "\n")

    resumed = RawTextNativeTailer().tail(
        trial,
        last_step_id=first.projection.steps[-1]["step_id"],
        agent_name="grok-build",
    )

    assert resumed.projection.total_tokens == 14_796 + 21_421


def test_the_configured_model_prices_a_grok_log_before_it_names_one(
    tmp_path: Path,
) -> None:
    """Grok names no model before `end`, so the configured one is priced instead."""
    trial, transcript = _raw_trial(tmp_path, agent="grok-build")
    transcript.write_text("\n".join(GROK_STREAM[:30]) + "\n")
    models: list[str | None] = []

    def estimate(model: str | None, _usage: dict) -> float:
        """Record which model was priced."""
        models.append(model)
        return 0.1

    result = RawTextNativeTailer(estimate_cost=estimate).tail(
        trial, last_step_id=0, agent_name="grok-build", model_name="grok-4.7"
    )

    assert models[-1] == "grok-4.7"
    assert result.projection.agent["model_name"] == "grok-4.7"


def test_a_final_record_loses_only_a_character_its_end_cuts_short():
    """The end of the file may cut a character short; any other invalid byte raises."""
    assert decode_final_record(b"stopped \xe2\x80") == "stopped "
    assert decode_final_record(bytearray("stopped \u2014".encode())) == "stopped \u2014"
    with pytest.raises(UnicodeDecodeError):
        decode_final_record(b"stopped \xff")
    with pytest.raises(UnicodeDecodeError):
        decode_final_record(b"\xe2\x80 stopped")


@pytest.mark.parametrize(
    ("harness", "fixture", "split_at", "expected_tools", "tokens"),
    [
        ("opencode-v2", "opencode-v2-stream.jsonl", 3, ["shell"], 15),
        ("kiro-cli", "kiro-cli-stream.jsonl", 4, ["fs_write", "run_command"], None),
    ],
)
def test_new_harness_tail_replays_pending_calls_on_restart(
    tmp_path: Path, harness, fixture, split_at, expected_tools, tokens
) -> None:
    """A partial call remains pending until its result and later boundary land."""
    lines = (FIXTURES / fixture).read_text().splitlines()
    trial, transcript = _raw_trial(tmp_path, agent=harness)
    transcript.write_text("\n".join(lines[:split_at]) + "\n")
    first = RawTextNativeTailer().tail(trial, last_step_id=0, agent_name=harness)
    if first.projection.steps:
        assert first.cursor is not None
        append_step_batch(
            trial,
            LiveStepBatch(
                cursor=first.cursor,
                steps=first.projection.steps,
                last_step_id=len(first.projection.steps),
                total_tokens=first.projection.total_tokens,
            ),
        )
    with transcript.open("a") as stream:
        stream.write("\n".join(lines[split_at:]) + "\n")
    resumed = RawTextNativeTailer().tail(
        trial, last_step_id=len(first.projection.steps), agent_name=harness
    )
    steps = [*first.projection.steps, *resumed.projection.steps]
    assert [
        c["function_name"] for step in steps for c in step.get("tool_calls", [])
    ] == expected_tools
    assert resumed.projection.total_tokens == tokens


@pytest.mark.parametrize("verifier", [False, True])
def test_invalid_step_id_does_not_leak_a_descriptor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verifier: bool
) -> None:
    """Reject negative IDs without leaving the selected transcript open."""
    trial, path = _raw_trial(tmp_path)
    if verifier:
        path = trial / "verifier" / "test-stdout.txt"
        path.parent.mkdir()
    path.write_text("message")
    opened: list[int] = []
    prepare = native_tail_module._prepare_native_file

    def track_open(fd: int) -> os.stat_result:
        """Remember any transcript opened before the argument error."""
        opened.append(fd)
        return prepare(fd)

    monkeypatch.setattr(native_tail_module, "_prepare_native_file", track_open)
    tailer = RawTextNativeTailer()
    tail = tailer.tail_verifier if verifier else tailer.tail
    with pytest.raises(ValueError, match="last_step_id"):
        tail(trial, last_step_id=-1, agent_name=RAW_AGENT)
    for fd in opened:
        with pytest.raises(OSError):
            os.fstat(fd)


def test_codex_default_waits_for_newline_and_keeps_pending_private(
    tmp_path: Path,
) -> None:
    """A default call keeps an incomplete Codex turn pending internally."""
    trial, path = _native_trial(tmp_path)
    path.write_text(_message("user", "hello"))
    tailer = CodexNativeTailer()
    first = tailer.tail(trial, last_step_id=0)
    assert first.projection.steps == []
    assert first.cursor and first.cursor.offset == 0
    assert not first.holds_pending
    with path.open("a") as out:
        out.write("\n" + _message("assistant", "pending") + "\n")
    second = tailer.tail(trial, last_step_id=0)
    assert [s["message"] for s in second.projection.steps] == ["hello"]
    assert not second.holds_pending and not second.source_exhausted


@pytest.mark.parametrize("restart", [False, True])
def test_codex_resume_finalizes_archived_turn_once(
    tmp_path: Path, restart: bool
) -> None:
    """A rename preserves pending output or lets a new reader replay from the cursor."""
    trial, path = _native_trial(tmp_path)
    first = _message("user", "request") + "\n"
    path.write_text(first + _message("assistant", "answer"))
    tailer = CodexNativeTailer()
    result = tailer.tail(trial, last_step_id=3, resume=native_tail_module.TailResume())
    assert [s["step_id"] for s in result.projection.steps] == [4]
    assert result.holds_pending and not result.has_unread_input
    assert result.cursor and result.cursor.offset == len(first.encode())
    st = path.stat()
    assert tailer.read_position(trial) == (
        str(path),
        (st.st_dev, st.st_ino),
        st.st_size,
    )
    archive = trial / "steps" / "draft"
    archive.mkdir(parents=True)
    (trial / "agent").rename(archive / "agent")
    if restart:
        tailer = CodexNativeTailer()
    resume = native_tail_module.TailResume("draft", result.cursor)
    end = tailer.tail(trial, last_step_id=4, resume=resume, final=True)
    assert [(s["step_id"], s["message"]) for s in end.projection.steps] == [
        (5, "answer")
    ]
    assert (
        end.cursor and end.cursor.offset == st.st_size and end.cursor.event_count == 2
    )
    assert end.cursor.source.startswith("steps/draft/agent/sessions/")
    assert end.source_exhausted and not end.holds_pending
    assert not tailer.tail(
        trial, last_step_id=5, resume=resume, final=True
    ).projection.steps


def test_raw_archive_then_replacement_uses_the_new_source(tmp_path: Path) -> None:
    """A matching move resumes at the prior byte, a replacement starts at zero."""
    trial, path = _raw_trial(tmp_path)
    path.write_text("first")
    tailer = RawTextNativeTailer()
    first = tailer.tail(trial, last_step_id=0, agent_name=RAW_AGENT)
    assert first.cursor
    step = trial / "steps" / "one"
    step.mkdir(parents=True)
    (trial / "agent").rename(step / "agent")
    moved = step / "agent" / path.name
    moved.write_text("first second")
    result = tailer.tail(
        trial,
        last_step_id=1,
        agent_name=RAW_AGENT,
        resume=native_tail_module.TailResume("one", first.cursor),
    )
    assert [s["message"] for s in result.projection.steps] == [" second"]
    replacement = step / "new"
    replacement.write_text("replacement")
    replacement.replace(moved)
    replaced = tailer.tail(
        trial,
        last_step_id=2,
        agent_name=RAW_AGENT,
        resume=native_tail_module.TailResume("one", result.cursor),
    )
    assert [s["message"] for s in replaced.projection.steps] == ["replacement"]
    assert tailer.read_position(trial) == (
        str(moved),
        (moved.stat().st_dev, moved.stat().st_ino),
        11,
    )


def test_step_inspection_and_verifier_resume(tmp_path: Path) -> None:
    """Inspect archives from the requested step and honor a prior phase announcement."""
    trial = tmp_path / "trial"
    root = trial / "steps"
    for name in ("old", "next", "other"):
        agent = root / name / "agent"
        agent.mkdir(parents=True)
        (agent / "team.log").write_text(name)
    verifier = root / "next" / "verifier"
    verifier.mkdir()
    (verifier / "test-stdout.txt").write_text("score")
    state = native_tail_module.inspect_trial_steps(
        trial, ("old", "next", "missing"), from_index=1
    )
    assert state.existing == {"old", "next"} and state.has_undeclared
    assert state.archived_agent == state.archived_verifier == {"next"}
    probe = native_tail_module.probe_source(
        trial, kind="agent", step_name="next", live_log="agent/team.log"
    )
    assert probe and probe.source == "steps/next/agent/team.log" and probe.size == 4
    out = RawTextNativeTailer().tail_verifier(
        trial,
        last_step_id=7,
        agent_name=RAW_AGENT,
        resume=native_tail_module.TailResume("next", already_announced=True),
    )
    assert [s["message"] for s in out.projection.steps] == ["score"]
    assert out.cursor and native_tail_module.verifier_stdout_matches_cursor(
        trial, out.cursor, step_name="next"
    )


def test_relative_slices_and_exact_prefix_across_utf8(tmp_path: Path) -> None:
    """A byte slice can split a character without committing its leading byte."""
    trial, path = _raw_trial(tmp_path)
    path.write_text("a€b")
    source = f"agent/{path.name}"
    got = native_tail_module.read_source_slice(trial, source, 0, 2)
    assert got and native_tail_module.decode_to_boundary(got[0]) == ("a", b"\xe2")
    next_part = native_tail_module.read_source_slice(trial, source, 1)
    assert next_part and next_part[0].decode() == "€b"
    assert next_part[2] == "sha256:" + hashlib.sha256(b"a").hexdigest()
    assert native_tail_module.read_source_slice(trial, source, 6) is None
    prefix = trial / "prefix"
    prefix.write_text("a€")
    expected = "sha256:" + hashlib.sha256("a€".encode()).hexdigest()
    assert native_tail_module.file_has_exact_prefix(
        trial, prefix_source="prefix", target_source=source
    ) == (4, expected)
    prefix.write_text("a£")
    assert (
        native_tail_module.file_has_exact_prefix(
            trial, prefix_source="prefix", target_source=source
        )
        is None
    )


def test_relative_readers_reject_unsafe_or_oversized_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep relative reads below the trial and enforce the existing source budget."""
    trial, path = _raw_trial(tmp_path)
    path.write_text("12345")
    (trial / "linked").symlink_to(path.parent)
    (trial / "alias").symlink_to(path)
    for unsafe in ("../outside", str(path), "alias", f"linked/{path.name}", "a\0b"):
        with pytest.raises(TailLimitError):
            native_tail_module.read_source_slice(trial, unsafe, 0)
    monkeypatch.setattr(native_tail_module, "MAX_SOURCE_BYTES", 4)
    with pytest.raises(TailLimitError):
        native_tail_module.read_source_slice(trial, f"agent/{path.name}", 0, 1)


@pytest.mark.parametrize("prefix", [False, True])
def test_relative_readers_discard_changed_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prefix: bool
) -> None:
    """A rewrite after pread must not certify the old bytes against a new file."""
    path = tmp_path / "input"
    path.write_bytes(b"abc")
    (tmp_path / "prefix").write_bytes(b"abc")
    pread = os.pread

    def replace_content(fd: int, count: int, offset: int) -> bytes:
        """Change the target after its first bytes have been copied."""
        chunk = pread(fd, count, offset)
        if os.fstat(fd).st_ino == path.stat().st_ino:
            path.write_bytes(b"changed")
        return chunk

    monkeypatch.setattr(os, "pread", replace_content)
    if prefix:
        assert (
            native_tail_module.file_has_exact_prefix(
                tmp_path, prefix_source="prefix", target_source="input"
            )
            is None
        )
    else:
        with pytest.raises(TailLimitError):
            native_tail_module.read_source_slice(tmp_path, "input", 0)


def test_relative_json_checks_config_permissions_and_size(tmp_path: Path) -> None:
    """Only an intact private-writer JSON object can select resume behavior."""
    path = tmp_path / "config.json"
    read = native_tail_module.read_relative_json
    path.write_bytes(b'{"agent":{}}')
    assert read(tmp_path, path.name, max_bytes=12) == {"agent": {}}
    assert read(tmp_path, path.name, max_bytes=11) is None
    for malformed in (b"[1]", b"{"):
        path.write_bytes(malformed)
        assert read(tmp_path, path.name, max_bytes=12) is None
    path.write_bytes(b"{}")
    path.chmod(0o664)
    assert read(tmp_path, path.name, max_bytes=12) is None
    assert path.stat().st_mode & 0o020


def test_relative_read_closes_descriptor_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An interrupted read releases the log and unsupported traversal cannot read it."""
    (tmp_path / "log").write_text("text")
    opened: list[int] = []

    def interrupt(fd: int, count: int, offset: int) -> bytes:
        """Fail after the log has been opened."""
        opened.append(fd)
        raise OSError("interrupted")

    monkeypatch.setattr(os, "pread", interrupt)
    with pytest.raises(OSError, match="interrupted"):
        native_tail_module.read_source_slice(tmp_path, "log", 0)
    with pytest.raises(OSError):
        os.fstat(opened[0])
    monkeypatch.delattr(os, "pread")
    with pytest.raises(TailLimitError, match="unavailable"):
        native_tail_module.read_source_slice(tmp_path, "log", 0)


def test_codex_final_waits_for_unread_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finalization flushes the turn once the last byte has arrived."""
    trial, path = _native_trial(tmp_path)
    payload = _message("assistant", "answer").encode()
    path.write_bytes(payload)
    monkeypatch.setattr(native_tail_module, "MAX_READ_BYTES_PER_POLL", len(payload) - 1)
    tailer = CodexNativeTailer()
    first = tailer.tail(trial, last_step_id=0, final=True)
    assert first.has_unread_input and first.holds_pending
    assert not first.projection.steps and first.cursor and first.cursor.offset == 0
    last = tailer.tail(trial, last_step_id=0, final=True)
    assert last.source_exhausted and not last.holds_pending
    assert [s["message"] for s in last.projection.steps] == ["answer"]
    assert last.cursor and last.cursor.offset == len(payload)


def test_explicit_resume_refuses_a_changed_history(tmp_path: Path) -> None:
    """A matching inode cannot resume past rewritten bytes."""
    trial, log = _native_trial(tmp_path)
    log.write_text(_message("user", "first") + "\n")
    result = CodexNativeTailer().tail(trial, last_step_id=0)
    assert result.cursor
    log.write_text(_message("user", "other") + "\n")
    with pytest.raises(TailLimitError):
        CodexNativeTailer().tail(
            trial,
            last_step_id=1,
            resume=native_tail_module.TailResume(prior_cursor=result.cursor),
        )


def test_step_probes_reject_unsafe_names_and_links(tmp_path: Path) -> None:
    """A step archive must stay in the declared tree, including its subfolders."""
    steps = tmp_path / "steps"
    steps.mkdir()
    (steps / "link").symlink_to(tmp_path)
    with pytest.raises(TailLimitError):
        native_tail_module.inspect_trial_steps(tmp_path, ("link",))
    for name in ("link", "..", "one/two"):
        with pytest.raises(TailLimitError):
            native_tail_module.probe_source(tmp_path, kind="sessions", step_name=name)
    for log in ("../file", "verifier/test-stdout.txt"):
        with pytest.raises(TailLimitError):
            native_tail_module.probe_source(tmp_path, kind="agent", live_log=log)
    with pytest.raises(ValueError):
        native_tail_module.probe_source(tmp_path, kind="invalid")
