"""Security and crash-recovery contract for live trajectory control files."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from uuid import UUID, uuid4

import pytest

import ge_core.live_trajectory as live_module
from ge_core.gcp_batch.objects import LocalNamedObjectStore
from ge_core.live.publisher import LiveTrialPublisher
from ge_core.live_relay import LiveRelayPush, LiveRelayReader, live_prefix
from ge_core.live_trajectory import (
    LiveStepBatch,
    LiveStreamMeta,
    LiveStreamState,
    LiveTailCursor,
    TrajectoryAvailability,
    append_step,
    append_step_batch,
    authoritative_trajectory_state,
    list_live_streams,
    make_stream_ref,
    parse_stream_ref,
    read_authoritative,
    read_latest_step_batch,
    read_meta,
    read_steps,
    read_tail_cursor,
    read_usage_state,
    remove_tail_cursor,
    safe_trial_directory,
    write_authoritative,
    write_meta,
    write_tail_cursor,
)

JOB_ID = UUID("11111111-2222-4333-8444-555555555555")


def _trial(tmp_path: Path, name: str = "task__trial") -> Path:
    trial = tmp_path / name
    trial.mkdir()
    return trial


def _cursor(*, offset: int, events: int) -> LiveTailCursor:
    return LiveTailCursor(
        source="sessions/rollout.jsonl",
        device=1,
        inode=2,
        offset=offset,
        checkpoint_sha256=f"sha256:{'a' * 64}",
        event_count=events,
    )


def _batch(step_id: int) -> LiveStepBatch:
    return LiveStepBatch(
        cursor=_cursor(offset=step_id * 100, events=step_id),
        steps=[{"step_id": step_id, "message": f"step {step_id}"}],
        last_step_id=step_id,
        model_name="gpt-5-mini",
        total_tokens=step_id * 10,
    )


def test_stream_refs_are_canonical_and_reject_paths() -> None:
    reference = make_stream_ref(JOB_ID, "task__trial")

    assert parse_stream_ref(reference) == (JOB_ID, "task__trial")
    for unsafe in ("", ".", "..", "../trial", "trial/name", " trial"):
        with pytest.raises(ValueError):
            make_stream_ref(JOB_ID, unsafe)


def test_control_round_trip_is_private_and_meta_does_not_duplicate_trajectory(
    tmp_path: Path,
) -> None:
    trial = _trial(tmp_path)
    (trial / ".ge-live").mkdir(mode=0o777)
    (trial / ".ge-live").chmod(0o777)
    authoritative = {"schema_version": "ATIF-v1.7", "steps": [{"message": "done"}]}
    meta = LiveStreamMeta(
        stream_ref=make_stream_ref(JOB_ID, trial.name),
        trial_name=trial.name,
        agent_name="codex",
        state=LiveStreamState.COMPLETE,
        trial_id=uuid4(),
        authoritative_trajectory=authoritative,
    )

    write_meta(trial, meta)
    write_authoritative(trial, authoritative, stream_ref=meta.stream_ref)
    write_tail_cursor(trial, _cursor(offset=100, events=1))

    assert read_meta(trial) == meta.model_copy(
        update={"authoritative_trajectory": None}
    )
    assert read_authoritative(trial, stream_ref=meta.stream_ref) == authoritative
    assert read_tail_cursor(trial) == _cursor(offset=100, events=1)
    assert stat.S_IMODE((trial / ".ge-live").stat().st_mode) == 0o700
    assert all(
        stat.S_IMODE(path.stat().st_mode) == 0o600
        for path in (trial / ".ge-live").iterdir()
    )
    assert "authoritative_trajectory" not in json.loads(
        (trial / ".ge-live" / "meta.json").read_text(encoding="utf-8")
    )

    remove_tail_cursor(trial)
    assert read_tail_cursor(trial) is None


def test_oversized_meta_is_refused_without_replacing_valid_state(
    tmp_path: Path,
) -> None:
    trial = _trial(tmp_path)
    valid = LiveStreamMeta(
        stream_ref=make_stream_ref(JOB_ID, trial.name),
        trial_name=trial.name,
        agent_name="codex",
        state=LiveStreamState.RUNNING,
    )
    write_meta(trial, valid)

    with pytest.raises(ValueError, match="metadata exceeds size limit"):
        write_meta(trial, valid.model_copy(update={"detail": "x" * (64 * 1024)}))

    assert read_meta(trial) == valid


def test_removing_an_absent_cursor_is_idempotent(tmp_path: Path) -> None:
    remove_tail_cursor(_trial(tmp_path))
    remove_tail_cursor(tmp_path / "missing-trial")


def test_batch_append_repairs_a_partial_crash_tail(tmp_path: Path) -> None:
    trial = _trial(tmp_path)
    append_step_batch(trial, _batch(1))
    steps = trial / ".ge-live" / "steps.jsonl"
    with steps.open("ab") as handle:
        handle.write(b'{"cursor":{"partial":true}')

    append_step_batch(trial, _batch(2))

    assert [step["step_id"] for step in read_steps(trial)] == [1, 2]
    assert read_steps(trial, after=1) == [{"step_id": 2, "message": "step 2"}]
    assert read_latest_step_batch(trial) == _batch(2)
    assert steps.read_bytes().endswith(b"\n")


def test_an_ordinary_batch_carries_no_restart_key_for_a_reader_one_release_behind(
    tmp_path: Path,
) -> None:
    """450 review P1: `LiveStepBatch` forbids extra keys, so a VM writing
    `"restart": false` on every batch would wedge an API without the field."""
    trial = _trial(tmp_path)
    append_step_batch(trial, _batch(1))

    record = (trial / ".ge-live" / "steps.jsonl").read_text().splitlines()[0]

    assert '"restart"' not in record
    assert read_latest_step_batch(trial) == _batch(1)


def test_concurrent_batch_writers_are_serialized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trial = _trial(tmp_path)
    first_at_seek = threading.Event()
    release_first = threading.Event()
    original_lseek = os.lseek

    def blocking_first_seek(descriptor: int, position: int, how: int) -> int:
        if how == os.SEEK_END and not first_at_seek.is_set():
            first_at_seek.set()
            assert release_first.wait(timeout=2)
        return original_lseek(descriptor, position, how)

    monkeypatch.setattr(os, "lseek", blocking_first_seek)
    errors: list[BaseException] = []

    def publish(batch: LiveStepBatch) -> None:
        try:
            append_step_batch(trial, batch)
        except BaseException as error:  # pragma: no cover - asserted below
            errors.append(error)

    first = threading.Thread(target=publish, args=(_batch(1),))
    second = threading.Thread(target=publish, args=(_batch(2),))
    first.start()
    assert first_at_seek.wait(timeout=2)
    second.start()
    time.sleep(0.05)
    assert second.is_alive(), "second writer bypassed the live-file lock"
    release_first.set()
    first.join(timeout=2)
    second.join(timeout=2)

    assert not first.is_alive() and not second.is_alive()
    assert errors == []
    assert sorted(step["step_id"] for step in read_steps(trial)) == [1, 2]


def test_batch_reader_waits_for_durable_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trial = _trial(tmp_path)
    writer_at_fsync = threading.Event()
    release_writer = threading.Event()
    original_fsync = os.fsync

    def blocking_file_fsync(descriptor: int) -> None:
        if stat.S_ISREG(os.fstat(descriptor).st_mode) and not writer_at_fsync.is_set():
            writer_at_fsync.set()
            assert release_writer.wait(timeout=2)
        original_fsync(descriptor)

    monkeypatch.setattr(os, "fsync", blocking_file_fsync)
    writer = threading.Thread(target=append_step_batch, args=(trial, _batch(1)))
    observed: list[LiveStepBatch | None] = []
    reader = threading.Thread(
        target=lambda: observed.append(read_latest_step_batch(trial))
    )
    writer.start()
    assert writer_at_fsync.wait(timeout=2)
    reader.start()
    time.sleep(0.05)
    assert reader.is_alive(), "reader consumed the batch before its fsync"
    release_writer.set()
    writer.join(timeout=2)
    reader.join(timeout=2)

    assert observed == [_batch(1)]


def test_failed_batch_fsync_rolls_back_visible_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trial = _trial(tmp_path)
    original_fsync = os.fsync
    failed = False

    def fail_first_file_fsync(descriptor: int) -> None:
        nonlocal failed
        if stat.S_ISREG(os.fstat(descriptor).st_mode) and not failed:
            failed = True
            raise OSError("injected batch fsync failure")
        original_fsync(descriptor)

    monkeypatch.setattr(os, "fsync", fail_first_file_fsync)

    with pytest.raises(OSError, match="injected batch fsync failure"):
        append_step_batch(trial, _batch(1))

    assert read_latest_step_batch(trial) is None
    assert read_steps(trial) == []


def test_reader_durably_adopts_complete_batch_after_writer_sigkill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trial = _trial(tmp_path)
    program = "\n".join(
        (
            "import os, stat",
            "from pathlib import Path",
            "import ge_core.live_trajectory as live",
            "from ge_core.live_trajectory import (",
            "    LiveStepBatch, LiveTailCursor, append_step_batch,",
            ")",
            "real_fsync = os.fsync",
            "def die_before_file_fsync(fd):",
            "    if stat.S_ISREG(os.fstat(fd).st_mode): os._exit(91)",
            "    real_fsync(fd)",
            "live.os.fsync = die_before_file_fsync",
            f"trial = Path({str(trial)!r})",
            "cursor = LiveTailCursor(",
            "    source='native', device=1, inode=2, offset=1,",
            "    checkpoint_sha256='sha256:' + 'a' * 64, event_count=1,",
            ")",
            "append_step_batch(",
            "    trial, LiveStepBatch(",
            "        cursor=cursor, steps=[{'step_id': 1}], last_step_id=1,",
            "    ),",
            ")",
        )
    )
    crashed = subprocess.run(
        [sys.executable, "-c", program], capture_output=True, text=True, timeout=2
    )
    assert crashed.returncode == 91
    assert (trial / ".ge-live" / "steps.jsonl").read_bytes().endswith(b"\n")

    original_fsync = os.fsync
    synced: list[str] = []

    def record_fsync(descriptor: int) -> None:
        mode = os.fstat(descriptor).st_mode
        synced.append("file" if stat.S_ISREG(mode) else "directory")
        original_fsync(descriptor)

    monkeypatch.setattr(os, "fsync", record_fsync)

    assert read_latest_step_batch(trial) is not None
    assert synced == ["file", "directory"]


def test_single_step_append_preserves_prior_records_at_total_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trial = _trial(tmp_path)
    monkeypatch.setattr(live_module, "_MAX_TRAJECTORY_BYTES", 90)
    first = {"step_id": 1, "message": "a" * 30}
    append_step(trial, first)

    with pytest.raises(ValueError, match="trajectory exceeds size limit"):
        append_step(trial, {"step_id": 2, "message": "b" * 30})

    assert read_steps(trial) == [first]


def test_a_step_and_batch_of_any_size_round_trip_whole(tmp_path: Path) -> None:
    """S5: a 3 MiB step is appended, read back and batched without being dropped."""
    trial = _trial(tmp_path)
    big = {"step_id": 1, "steps": [], "message": "m" * (3 * 1024 * 1024)}
    append_step(trial, big)
    assert read_steps(trial) == [big]

    batch_trial = _trial(tmp_path, "batch__trial")
    batch = _batch(1).model_copy(update={"steps": [big]})
    append_step_batch(batch_trial, batch)
    assert read_latest_step_batch(batch_trial) == batch
    assert read_steps(batch_trial) == [big]


def test_latest_batch_skips_complete_unrecognized_records(tmp_path: Path) -> None:
    trial = _trial(tmp_path)
    append_step_batch(trial, _batch(1))
    append_step(trial, {"step_id": 2, "cursor": "not-a-batch"})
    append_step_batch(trial, _batch(3))

    assert read_latest_step_batch(trial) == _batch(3)


@pytest.mark.parametrize(
    "tail",
    [
        b"",
        b'{"step_id": 9, "message": "a plain step"}\n',
        b'{"step_id": 9, "cursor": "not-a-batch"}\n',
        b"not json\n",
        b"[]\n",
        b"\xff\n",
        b"\n",
        b'{"cursor": {"partial": true}',
        _batch(3).model_dump_json().encode(),
    ],
)
def test_latest_batch_is_the_last_valid_one_whatever_follows_it(
    tmp_path: Path, tail: bytes
) -> None:
    """A record that is no batch, or a line that was never finished, is passed over."""
    trial = _trial(tmp_path)
    append_step_batch(trial, _batch(1))
    append_step_batch(trial, _batch(2))
    with (trial / ".ge-live" / "steps.jsonl").open("ab") as handle:
        handle.write(tail)

    assert read_latest_step_batch(trial) == _batch(2)


def test_latest_batch_is_found_wherever_the_first_read_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The end of the stream is read first; a batch it cuts is read with the whole."""
    trial = _trial(tmp_path)
    for step_id in (1, 2, 3):
        append_step_batch(trial, _batch(step_id))
    payload = (trial / ".ge-live" / "steps.jsonl").read_bytes()
    record = len(payload.splitlines(keepends=True)[-1])

    for last in (1, record - 1, record, record + 1, len(payload), len(payload) + 1):
        monkeypatch.setattr(live_module, "_STREAM_END_BYTES", last)
        assert read_latest_step_batch(trial) == _batch(3), last


def test_latest_batch_costs_the_same_however_long_the_stream_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """STA-1581: every live update asks for it several times, so its work must not
    grow with the batches already there."""
    trial = _trial(tmp_path)
    monkeypatch.setattr(live_module, "_STREAM_END_BYTES", 600)
    parsed: list[object] = []
    read: list[int] = []
    loads, os_read = json.loads, os.read

    def counted_loads(value: str | bytes) -> object:
        """Note each record that is parsed."""
        parsed.append(value)
        return loads(value)

    def counted_read(descriptor: int, length: int) -> bytes:
        """Note how much is read."""
        chunk = os_read(descriptor, length)
        read.append(len(chunk))
        return chunk

    work = []
    for step_id in range(1, 21):
        append_step_batch(trial, _batch(step_id))
        if step_id in (3, 20):
            with monkeypatch.context() as patched:
                patched.setattr(live_module.json, "loads", counted_loads)
                patched.setattr(live_module.os, "read", counted_read)
                assert read_latest_step_batch(trial) == _batch(step_id)
            work.append((len(parsed), sum(read)))
            parsed.clear()
            read.clear()

    assert work == [(1, 600), (1, 600)]


def test_cursor_only_batch_cannot_regress_the_native_checkpoint(tmp_path: Path) -> None:
    trial = _trial(tmp_path)
    append_step_batch(trial, _batch(1))
    advanced = LiveStepBatch(
        cursor=_cursor(offset=500, events=5),
        steps=[],
        last_step_id=1,
    )
    append_step_batch(trial, advanced)

    with pytest.raises(ValueError, match="native cursor is stale"):
        append_step_batch(
            trial,
            LiveStepBatch(
                cursor=_cursor(offset=400, events=4),
                steps=[],
                last_step_id=1,
            ),
        )

    assert read_latest_step_batch(trial) == advanced


def _native_message(log_kind: str, message: str) -> str:
    """Encode a single message in the trial's native log shape."""
    if log_kind == "rollout":
        event = {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"text": message}],
            },
        }
    elif log_kind == "stdout":
        event = {
            "type": "item.completed",
            "item": {"id": message, "type": "agent_message", "text": message},
        }
    else:
        return message + "\n"
    return json.dumps(event) + "\n"


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize(
    ("log_kind", "agent_name", "log_name"),
    [
        ("rollout", "codex", "agent/sessions/rollout.jsonl"),
        ("stdout", "codex", "agent/codex.txt"),
        ("raw", "qwen-coder", "agent/qwen-code.txt"),
    ],
)
def test_publish_after_in_place_truncation(
    tmp_path: Path, restart: bool, log_kind: str, agent_name: str, log_name: str
) -> None:
    """A shorter same-inode log advances the stream and still rejects stale cursors."""
    trial = _trial(tmp_path)
    native = trial / log_name
    native.parent.mkdir(parents=True)
    before = "the prior native log can be much longer than its replacement"
    native.write_text(_native_message(log_kind, before))
    original = native.stat()
    publisher = LiveTrialPublisher()
    publisher.publish(trial, job_id=JOB_ID, agent_name=agent_name)
    first = read_latest_step_batch(trial)
    assert first is not None and first.last_step_id == 1

    native.write_text(_native_message(log_kind, "reset"))
    rewritten = native.stat()
    assert (rewritten.st_dev, rewritten.st_ino) == (original.st_dev, original.st_ino)
    assert rewritten.st_size < first.cursor.offset
    if restart:
        publisher = LiveTrialPublisher()

    try:
        publisher.publish(trial, job_id=JOB_ID, agent_name=agent_name)
    except ValueError as exc:
        pytest.fail(f"The shorter same-inode log must publish: {exc}")
    reset = read_latest_step_batch(trial)
    assert reset is not None and reset.last_step_id == 2
    assert reset.cursor.offset == rewritten.st_size
    assert reset.cursor.generation == 1

    for stale in (
        first.cursor,
        reset.cursor.model_copy(update={"offset": 0}),
        reset.cursor.model_copy(update={"event_count": 0}),
        reset.cursor.model_copy(
            update={"checkpoint_sha256": first.cursor.checkpoint_sha256}
        ),
    ):
        with pytest.raises(ValueError, match="native cursor is stale"):
            append_step_batch(
                trial,
                reset.model_copy(update={"cursor": stale, "steps": []}),
            )
    assert read_latest_step_batch(trial) == reset

    with native.open("a") as output:
        output.write(_native_message(log_kind, "continued"))
    LiveTrialPublisher().publish(trial, job_id=JOB_ID, agent_name=agent_name)
    latest = read_latest_step_batch(trial)
    assert latest is not None and latest.cursor.generation == 1
    assert [
        (step["step_id"], step["message"].strip()) for step in read_steps(trial)
    ] == [
        (1, before),
        (2, "reset"),
        (3, "continued"),
    ]


def test_discarded_rollout_lookahead_keeps_the_committed_message(
    tmp_path: Path,
) -> None:
    """Truncation of an unfinished record keeps the committed checkpoint."""
    trial = _trial(tmp_path)
    native = trial / "agent/sessions/rollout.jsonl"
    native.parent.mkdir(parents=True)
    committed = _native_message("rollout", "committed")
    native.write_text(committed)
    publisher = LiveTrialPublisher()
    publisher.publish(trial, job_id=JOB_ID, agent_name="codex")
    first = read_latest_step_batch(trial)
    assert first is not None and first.last_step_id == 1

    with native.open("a") as output:
        output.write('{"type":"response_item","payload":')
    publisher.publish(trial, job_id=JOB_ID, agent_name="codex")
    assert read_latest_step_batch(trial) == first
    native.write_text(committed)
    publisher.publish(trial, job_id=JOB_ID, agent_name="codex")

    assert read_latest_step_batch(trial) == first
    assert [step["message"] for step in read_steps(trial)] == ["committed"]


@pytest.mark.asyncio
async def test_truncation_recovers_legacy_usage_and_relays_legacy_cursor_shape(
    tmp_path: Path,
) -> None:
    """Persist the new generation locally while keeping the relay batch readable."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    trial = _trial(output_dir)
    native = trial / "agent/claude-code.txt"
    native.parent.mkdir()

    def session(message: str, tokens: int, cost: float) -> str:
        """Create a native Claude message followed by its usage receipt."""
        events = [
            {"type": "system", "subtype": "init", "session_id": message},
            {
                "type": "assistant",
                "message": {
                    "id": message,
                    "content": [{"type": "text", "text": message}],
                },
            },
            {
                "type": "result",
                "session_id": message,
                "usage": {"input_tokens": tokens, "output_tokens": 0},
                "total_cost_usd": cost,
            },
        ]
        return "".join(json.dumps(event) + "\n" for event in events)

    native.write_text(session("the first priced session", 100, 1.0))
    previous = LiveTrialPublisher().publish(
        trial, job_id=JOB_ID, agent_name="claude-code"
    )
    assert (previous.total_tokens, previous.estimated_cost_usd) == (100, 1.0)
    first = read_latest_step_batch(trial)
    assert first is not None
    local_steps = trial / ".ge-live/steps.jsonl"
    original_line = local_steps.read_bytes()
    legacy_cursor = json.loads(original_line)["cursor"]
    assert set(legacy_cursor) == {
        "source",
        "device",
        "inode",
        "offset",
        "checkpoint_sha256",
        "event_count",
    }
    usage = json.loads((trial / ".ge-live/usage-state.json").read_bytes())
    assert usage["entries"][0]["key"]["cursor"] == legacy_cursor
    assert read_usage_state(trial, first) == usage["entries"][0]["state"]

    native.write_text(session("reset", 20, 0.2))
    assert native.stat().st_size < first.cursor.offset
    try:
        resumed = LiveTrialPublisher().publish(
            trial, job_id=JOB_ID, agent_name="claude-code"
        )
    except ValueError as exc:
        pytest.fail(f"The shorter priced session must publish: {exc}")
    assert (resumed.total_tokens, resumed.estimated_cost_usd) == (120, 1.2)
    reset = read_latest_step_batch(trial)
    assert reset is not None and reset.cursor.generation == 1
    assert read_usage_state(trial, reset) is not None

    store = LocalNamedObjectStore(tmp_path / "bucket")
    push = LiveRelayPush(store, job_id=JOB_ID, phase="agent")
    await push.sync(output_dir)
    prefix = f"{live_prefix(JOB_ID, 'agent')}{trial.name}/batches/"
    assert await store.read(f"{prefix}00000001.jsonl") == original_line
    reset_object = json.loads(await store.read(f"{prefix}00000002.jsonl"))
    assert set(reset_object["cursor"]) == set(legacy_cursor)
    reader = LiveRelayReader(store, job_id=JOB_ID, phase="agent")
    steps, sequence = await reader.steps(trial.name, after_sequence=0, after_step=0)
    assert sequence == 2
    assert [step["message"] for step in steps] == ["the first priced session", "reset"]


def test_control_reads_reject_existing_and_racing_hardlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trial = _trial(tmp_path)
    trajectory = {"schema_version": "ATIF-v1.7", "secret": "must not escape"}
    stream_ref = make_stream_ref(JOB_ID, trial.name)
    write_authoritative(trial, trajectory, stream_ref=stream_ref)
    source = trial / ".ge-live" / "trajectory.json"
    os.link(source, tmp_path / "existing-hardlink.json")
    assert read_authoritative(trial, stream_ref=stream_ref) is None

    (tmp_path / "existing-hardlink.json").unlink()
    identity = (source.stat().st_dev, source.stat().st_ino)
    original_read = os.read
    linked = False

    def link_during_read(descriptor: int, length: int) -> bytes:
        nonlocal linked
        current = os.fstat(descriptor)
        if (current.st_dev, current.st_ino) == identity and not linked:
            linked = True
            os.link(source, tmp_path / "racing-hardlink.json")
        return original_read(descriptor, length)

    monkeypatch.setattr(os, "read", link_during_read)

    assert read_authoritative(trial, stream_ref=stream_ref) is None
    assert linked


def test_authoritative_copy_is_bound_to_one_stream_identity(tmp_path: Path) -> None:
    trial = _trial(tmp_path)
    first = make_stream_ref(JOB_ID, trial.name)
    second = make_stream_ref(uuid4(), trial.name)
    trajectory = {"schema_version": "ATIF-v1.7", "steps": [{"message": "one"}]}

    write_authoritative(trial, trajectory, stream_ref=first)

    assert read_authoritative(trial, stream_ref=first) == trajectory
    assert read_authoritative(trial, stream_ref=second) is None


def test_authoritative_trajectory_state_reports_absent_for_a_never_written_file(
    tmp_path: Path,
) -> None:
    """419: a raw-floor agent never writes trajectory.json — absent, not refused."""
    trial = _trial(tmp_path)
    stream_ref = make_stream_ref(JOB_ID, trial.name)

    assert authoritative_trajectory_state(trial, stream_ref=stream_ref) == (
        TrajectoryAvailability.ABSENT,
        None,
    )


def test_authoritative_trajectory_state_reports_refused_for_a_hardlinked_copy(
    tmp_path: Path,
) -> None:
    trial = _trial(tmp_path)
    trajectory = {"schema_version": "ATIF-v1.7", "secret": "must not escape"}
    stream_ref = make_stream_ref(JOB_ID, trial.name)
    write_authoritative(trial, trajectory, stream_ref=stream_ref)
    os.link(trial / ".ge-live" / "trajectory.json", tmp_path / "attacker-hardlink.json")

    assert authoritative_trajectory_state(trial, stream_ref=stream_ref) == (
        TrajectoryAvailability.REFUSED,
        None,
    )


def test_authoritative_trajectory_state_reports_refused_for_invalid_utf8(
    tmp_path: Path,
) -> None:
    """Codex P2, PR 415: a UnicodeDecodeError is a refusal, not an aborted stream."""
    trial = _trial(tmp_path)
    stream_ref = make_stream_ref(JOB_ID, trial.name)
    write_authoritative(trial, {"schema_version": "ATIF-v1.7"}, stream_ref=stream_ref)
    (trial / ".ge-live" / "trajectory.json").write_bytes(b'{"stream_ref": "\xff"}')

    assert authoritative_trajectory_state(trial, stream_ref=stream_ref) == (
        TrajectoryAvailability.REFUSED,
        None,
    )


def test_authoritative_trajectory_state_reports_present_for_a_sealed_document(
    tmp_path: Path,
) -> None:
    trial = _trial(tmp_path)
    trajectory = {"schema_version": "ATIF-v1.7", "steps": [{"message": "done"}]}
    stream_ref = make_stream_ref(JOB_ID, trial.name)
    write_authoritative(trial, trajectory, stream_ref=stream_ref)

    assert authoritative_trajectory_state(trial, stream_ref=stream_ref) == (
        TrajectoryAvailability.PRESENT,
        trajectory,
    )


def test_control_read_rejects_symlink_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trial = _trial(tmp_path)
    write_meta(
        trial,
        LiveStreamMeta(
            stream_ref=make_stream_ref(JOB_ID, trial.name),
            trial_name=trial.name,
            agent_name="codex",
            state=LiveStreamState.RUNNING,
        ),
    )
    outside = tmp_path / "outside.json"
    outside.write_text(
        json.dumps(
            {
                "stream_ref": make_stream_ref(JOB_ID, trial.name),
                "trial_name": trial.name,
                "agent_name": "codex",
                "state": "complete",
                "detail": "outside secret",
            }
        ),
        encoding="utf-8",
    )
    original_open = live_module._open_control_file
    swapped = False

    def swap_before_open(directory_fd: int, name: str, flags: int) -> int:
        nonlocal swapped
        if name == "meta.json" and not swapped:
            swapped = True
            os.unlink(name, dir_fd=directory_fd)
            os.symlink(outside, name, dir_fd=directory_fd)
        return original_open(directory_fd, name, flags)

    monkeypatch.setattr(live_module, "_open_control_file", swap_before_open)

    assert read_meta(trial) is None
    assert swapped


def test_control_fifo_is_rejected_without_blocking(tmp_path: Path) -> None:
    trial = _trial(tmp_path)
    control = trial / ".ge-live"
    control.mkdir(mode=0o700)
    os.mkfifo(control / "meta.json", mode=0o600)
    os.mkfifo(control / "steps.jsonl", mode=0o600)
    program = "\n".join(
        (
            "from pathlib import Path",
            "from ge_core.live_trajectory import append_step, read_meta",
            f"trial = Path({str(trial)!r})",
            "assert read_meta(trial) is None",
            "try:",
            "    append_step(trial, {'step_id': 1})",
            "except (OSError, ValueError):",
            "    pass",
            "else:",
            "    raise AssertionError('FIFO was accepted')",
        )
    )

    completed = subprocess.run(
        [sys.executable, "-c", program], capture_output=True, text=True, timeout=2
    )
    assert completed.returncode == 0, completed.stderr


def test_live_directory_descriptor_closes_when_permission_repair_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trial = _trial(tmp_path)
    control = trial / ".ge-live"
    control.mkdir(mode=0o777)
    control.chmod(0o777)
    original_open = os.open
    original_close = os.close
    live_descriptor: int | None = None
    closed: list[int] = []

    def record_open(path, flags, *args, **kwargs):
        nonlocal live_descriptor
        descriptor = original_open(path, flags, *args, **kwargs)
        if path == live_module.LIVE_DIR:
            live_descriptor = descriptor
        return descriptor

    def record_close(descriptor: int) -> None:
        closed.append(descriptor)
        original_close(descriptor)

    def refuse_repair(descriptor: int, mode: int) -> None:
        raise PermissionError("denied")

    monkeypatch.setattr(os, "open", record_open)
    monkeypatch.setattr(os, "supports_dir_fd", os.supports_dir_fd | {record_open})
    monkeypatch.setattr(os, "close", record_close)
    monkeypatch.setattr(os, "fchmod", refuse_repair)

    with pytest.raises(PermissionError, match="denied"):
        live_module._open_live_directory(trial, create=False)

    assert live_descriptor is not None and live_descriptor in closed


def test_safe_trial_and_listing_fail_closed_on_mismatched_identity(
    tmp_path: Path,
) -> None:
    matching = _trial(tmp_path, "matching")
    mismatched = _trial(tmp_path, "mismatched")
    write_meta(
        matching,
        LiveStreamMeta(
            stream_ref=make_stream_ref(JOB_ID, matching.name),
            trial_name=matching.name,
            agent_name="codex",
            state=LiveStreamState.RUNNING,
        ),
    )
    write_meta(
        mismatched,
        LiveStreamMeta(
            stream_ref=make_stream_ref(uuid4(), mismatched.name),
            trial_name=mismatched.name,
            agent_name="codex",
            state=LiveStreamState.RUNNING,
        ),
    )

    assert safe_trial_directory(tmp_path, matching.name) == matching
    assert [stream.trial_name for stream in list_live_streams(tmp_path, JOB_ID)] == [
        matching.name
    ]

    invalid = LiveStreamMeta(
        stream_ref=make_stream_ref(JOB_ID, matching.name),
        trial_name="../other",
        agent_name="codex",
        state=LiveStreamState.RUNNING,
    )
    with pytest.raises(ValueError, match="invalid trial name"):
        write_meta(matching, invalid)
    with pytest.raises(ValueError, match="identity does not match"):
        write_meta(matching, invalid.model_copy(update={"trial_name": "other"}))

    meta_path = matching / ".ge-live" / "meta.json"
    meta_path.write_text(invalid.model_dump_json(), encoding="utf-8")
    assert read_meta(matching) is None
    assert list_live_streams(tmp_path, JOB_ID) == []

    outside = tmp_path / "outside"
    outside.mkdir()
    link = tmp_path / "linked"
    link.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="unsafe trial directory"):
        safe_trial_directory(tmp_path, link.name)


def test_live_stream_listing_fails_closed_at_output_and_trial_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _trial(tmp_path, "first")
    write_meta(
        first,
        LiveStreamMeta(
            stream_ref=make_stream_ref(JOB_ID, first.name),
            trial_name=first.name,
            agent_name="codex",
            state=LiveStreamState.RUNNING,
        ),
    )
    (tmp_path / "one.txt").touch()
    (tmp_path / "two.txt").touch()
    monkeypatch.setattr(live_module, "_MAX_LIVE_OUTPUT_ENTRIES", 2)

    assert list_live_streams(tmp_path, JOB_ID) == []

    (tmp_path / "one.txt").unlink()
    (tmp_path / "two.txt").unlink()
    second = _trial(tmp_path, "second")
    write_meta(
        second,
        LiveStreamMeta(
            stream_ref=make_stream_ref(JOB_ID, second.name),
            trial_name=second.name,
            agent_name="codex",
            state=LiveStreamState.RUNNING,
        ),
    )
    monkeypatch.setattr(live_module, "_MAX_LIVE_OUTPUT_ENTRIES", 4096)
    monkeypatch.setattr(live_module, "_MAX_LIVE_STREAMS", 1)

    assert list_live_streams(tmp_path, JOB_ID) == []


def test_read_meta_ignores_fields_a_newer_writer_added(tmp_path: Path) -> None:
    """An API a release behind the worker still streams (414: `live_tier`)."""
    trial = tmp_path / "task__trial"
    trial.mkdir()
    stream_ref = make_stream_ref(uuid4(), trial.name)
    meta = LiveStreamMeta(
        stream_ref=stream_ref,
        trial_name=trial.name,
        agent_name="pi",
        model_name=None,
        state=LiveStreamState.RUNNING,
        last_step_id=1,
    )
    write_meta(trial, meta)
    control = trial / ".ge-live" / "meta.json"
    payload = json.loads(control.read_text())
    payload["field_from_the_future"] = {"nested": True}
    control.write_text(json.dumps(payload))  # the newer writer's file, in place
    restored = read_meta(trial)
    assert restored is not None
    assert restored.last_step_id == 1
    assert not hasattr(restored, "field_from_the_future")
