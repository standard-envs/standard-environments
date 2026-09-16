"""The live relay: a VM pushes its `.ge-live/` files to a lane's object prefix, the
worker pulls them into the same file contract the API already reads (414)."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

from ge_core.gcp_batch.objects import LocalNamedObjectStore
from ge_core.live_relay import LiveRelayPull, LiveRelayPush, live_prefix
from ge_core.live_trajectory import (
    LiveStepBatch,
    LiveStreamMeta,
    LiveStreamState,
    LiveTailCursor,
    append_step_batch,
    make_stream_ref,
    read_latest_step_batch,
    read_meta,
    read_steps,
    write_meta,
)

JOB_ID = uuid4()
PHASE = "agent"


def _cursor(offset: int) -> LiveTailCursor:
    return LiveTailCursor(
        source="agent/claude-code.txt",
        device=1,
        inode=2,
        offset=offset,
        checkpoint_sha256=f"sha256:{'a' * 64}",
        event_count=offset,
    )


def _publish_step(trial: Path, step_id: int, *, state=LiveStreamState.RUNNING) -> None:
    stream_ref = make_stream_ref(JOB_ID, trial.name)
    append_step_batch(
        trial,
        LiveStepBatch(
            stream_ref=stream_ref,
            cursor=_cursor(step_id * 100),
            steps=[
                {
                    "step_id": step_id,
                    "timestamp": None,
                    "source": "agent",
                    "message": f"step {step_id}",
                }
            ],
            last_step_id=step_id,
            model_name="claude-haiku-4-5-20251001",
        ),
    )
    write_meta(
        trial,
        LiveStreamMeta(
            stream_ref=stream_ref,
            trial_name=trial.name,
            agent_name="claude-code",
            model_name="claude-haiku-4-5-20251001",
            state=state,
            last_step_id=step_id,
            live_tier="incremental",
        ),
    )


def _trial(root: Path, name: str = "task__trial") -> Path:
    trial = root / name
    (trial / "agent").mkdir(parents=True)
    return trial


class _CountingStore(LocalNamedObjectStore):
    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.writes: list[str] = []

    async def write(self, name: str, data: bytes) -> None:
        self.writes.append(name)
        await super().write(name, data)


async def test_push_then_pull_reproduces_the_live_directory(tmp_path: Path) -> None:
    source_out = tmp_path / "vm" / "jobs" / str(JOB_ID)
    trial = _trial(source_out)
    _publish_step(trial, 1)
    _publish_step(trial, 2)
    store = _CountingStore(tmp_path / "bucket")
    push = LiveRelayPush(store, job_id=JOB_ID, phase=PHASE)

    assert await push.sync(source_out) == 3
    prefix = live_prefix(JOB_ID, PHASE)
    assert prefix == f"jobs/{JOB_ID}/agent/live/"
    assert [n async for n in store.names(prefix)] == [
        f"{prefix}task__trial/batches/00000001.jsonl",
        f"{prefix}task__trial/batches/00000002.jsonl",
        f"{prefix}task__trial/meta.json",
    ]
    # Nothing changed: nothing is re-uploaded.
    assert await push.sync(source_out) == 0

    worker_out = tmp_path / "worker" / "grader" / "jobs" / str(JOB_ID)
    worker_out.mkdir(parents=True)
    pull = LiveRelayPull(store, job_id=JOB_ID, phase=PHASE)
    report = await pull.pull(worker_out)
    assert report.trials == ["task__trial"]
    assert report.batches_applied == 2
    mirrored = worker_out / "task__trial"
    assert read_steps(mirrored) == read_steps(trial)
    assert read_meta(mirrored) == read_meta(trial)
    assert read_latest_step_batch(mirrored) == read_latest_step_batch(trial)

    # Pull is idempotent, with or without its cursor file.
    assert (await pull.pull(worker_out)).batches_applied == 0
    (mirrored / ".ge-live" / "relay-cursor.json").unlink()
    assert (
        await LiveRelayPull(store, job_id=JOB_ID, phase=PHASE).pull(worker_out)
    ).batches_applied == 0
    assert len(read_steps(mirrored)) == 2

    # A third step on the VM lands as one more object and one more step.
    _publish_step(trial, 3)
    assert await push.sync(source_out) == 2  # the batch and the changed meta
    assert (await pull.pull(worker_out)).batches_applied == 1
    assert [s["step_id"] for s in read_steps(mirrored)] == [1, 2, 3]
    assert read_meta(mirrored).last_step_id == 3


async def test_push_ships_a_bounded_log_tail_only_when_it_changes(
    tmp_path: Path,
) -> None:
    source_out = tmp_path / "vm" / "jobs" / str(JOB_ID)
    source_out.mkdir(parents=True)
    harbor_log = tmp_path / "vm" / "harbor.log"
    harbor_log.write_text("x" * 300_000 + "END")
    store = _CountingStore(tmp_path / "bucket")
    push = LiveRelayPush(store, job_id=JOB_ID, phase=PHASE)

    assert await push.sync(source_out, harbor_log=harbor_log) == 1
    tail = await store.read(f"{live_prefix(JOB_ID, PHASE)}harbor.log.tail")
    assert len(tail) == 256 * 1024
    assert tail.endswith(b"END")
    assert await push.sync(source_out, harbor_log=harbor_log) == 0
    with harbor_log.open("a") as stream:
        stream.write("\nmore")
    assert await push.sync(source_out, harbor_log=harbor_log) == 1
    report = await LiveRelayPull(store, job_id=JOB_ID, phase=PHASE).pull(source_out)
    assert report.log_tail is not None and report.log_tail.endswith(b"END\nmore")


async def test_pull_never_regresses_a_sealed_stream(tmp_path: Path) -> None:
    source_out = tmp_path / "vm" / "jobs" / str(JOB_ID)
    trial = _trial(source_out)
    _publish_step(trial, 1)
    store = LocalNamedObjectStore(tmp_path / "bucket")
    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(source_out)

    worker_out = tmp_path / "worker"
    mirrored = _trial(worker_out)
    _publish_step(mirrored, 1, state=LiveStreamState.COMPLETE)

    await LiveRelayPull(store, job_id=JOB_ID, phase=PHASE).pull(worker_out)
    assert read_meta(mirrored).state is LiveStreamState.COMPLETE


async def test_push_skips_trials_without_live_files_and_foreign_names(
    tmp_path: Path,
) -> None:
    source_out = tmp_path / "vm" / "jobs" / str(JOB_ID)
    _trial(source_out, "no-live-yet")
    (source_out / "not a trial name!").mkdir(parents=True)
    store = _CountingStore(tmp_path / "bucket")
    assert await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(source_out) == 0
    assert store.writes == []


async def test_pull_ignores_objects_that_are_not_valid_batches(tmp_path: Path) -> None:
    store = LocalNamedObjectStore(tmp_path / "bucket")
    prefix = live_prefix(JOB_ID, PHASE)
    await store.write(f"{prefix}task__trial/batches/00000001.jsonl", b"not json\n")
    await store.write(
        f"{prefix}task__trial/meta.json", json.dumps({"bogus": 1}).encode()
    )
    worker_out = tmp_path / "worker"
    worker_out.mkdir()
    report = await LiveRelayPull(store, job_id=JOB_ID, phase=PHASE).pull(worker_out)
    assert report.batches_applied == 0
    assert read_meta(worker_out / "task__trial") is None


async def test_pull_stops_at_an_unreadable_batch_and_retries_it_next_time(
    tmp_path: Path, caplog
) -> None:
    """A bad batch followed by a good one must not advance the cursor past it."""
    source_out = tmp_path / "vm" / "jobs" / str(JOB_ID)
    trial = _trial(source_out)
    _publish_step(trial, 1)
    _publish_step(trial, 2)
    store = LocalNamedObjectStore(tmp_path / "bucket")
    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(source_out)
    prefix = live_prefix(JOB_ID, PHASE)
    first = f"{prefix}task__trial/batches/00000001.jsonl"
    good = await store.read(first)
    await store.write(first, b"not json\n")

    worker_out = tmp_path / "worker"
    worker_out.mkdir()
    pull = LiveRelayPull(store, job_id=JOB_ID, phase=PHASE)
    with caplog.at_level("WARNING", logger="ge_core.live_relay"):
        report = await pull.pull(worker_out)
    assert report.batches_applied == 0
    assert read_steps(worker_out / "task__trial") == []
    assert any("00000001.jsonl unreadable" in r.message for r in caplog.records)

    # The object is readable on the next poll: both batches land, in order.
    await store.write(first, good)
    assert (await pull.pull(worker_out)).batches_applied == 2
    assert [s["step_id"] for s in read_steps(worker_out / "task__trial")] == [1, 2]


async def test_push_keeps_its_sequence_when_the_steps_file_is_rewritten(
    tmp_path: Path,
) -> None:
    source_out = tmp_path / "vm" / "jobs" / str(JOB_ID)
    trial = _trial(source_out)
    _publish_step(trial, 1)
    _publish_step(trial, 2)
    store = LocalNamedObjectStore(tmp_path / "bucket")
    push = LiveRelayPush(store, job_id=JOB_ID, phase=PHASE)
    await push.sync(source_out)
    worker_out = tmp_path / "worker"
    worker_out.mkdir()
    pull = LiveRelayPull(store, job_id=JOB_ID, phase=PHASE)
    assert (await pull.pull(worker_out)).batches_applied == 2

    # The file is rewritten shorter, holding only a newer record.
    _publish_step(trial, 3)
    steps_file = trial / ".ge-live" / "steps.jsonl"
    steps_file.write_bytes(steps_file.read_bytes().splitlines(keepends=True)[-1])
    await push.sync(source_out)
    prefix = live_prefix(JOB_ID, PHASE)
    names = [n async for n in store.names(f"{prefix}task__trial/batches/")]
    assert names[-1] == f"{prefix}task__trial/batches/00000003.jsonl"
    assert (await pull.pull(worker_out)).batches_applied == 1
    assert [s["step_id"] for s in read_steps(worker_out / "task__trial")] == [1, 2, 3]


async def test_push_resumes_the_sequence_a_previous_process_left_in_the_store(
    tmp_path: Path,
) -> None:
    """A retried VM (spot preemption) starts a fresh push over a fresh job dir;
    it must continue the sequence, never overwrite what the first VM pushed."""
    first_out = tmp_path / "vm1" / "jobs" / str(JOB_ID)
    trial = _trial(first_out)
    _publish_step(trial, 1)
    _publish_step(trial, 2)
    store = LocalNamedObjectStore(tmp_path / "bucket")
    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(first_out)
    prefix = live_prefix(JOB_ID, PHASE)
    first = await store.read(f"{prefix}task__trial/batches/00000001.jsonl")
    second = await store.read(f"{prefix}task__trial/batches/00000002.jsonl")

    retry_out = tmp_path / "vm2" / "jobs" / str(JOB_ID)
    retried = _trial(retry_out)
    _publish_step(retried, 1)  # the retried phase starts its stream over
    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(retry_out)
    names = [n async for n in store.names(f"{prefix}task__trial/batches/")]
    assert names[-1] == f"{prefix}task__trial/batches/00000003.jsonl"
    assert await store.read(f"{prefix}task__trial/batches/00000001.jsonl") == first
    assert await store.read(f"{prefix}task__trial/batches/00000002.jsonl") == second


async def test_pull_defers_meta_until_every_earlier_batch_applied(
    tmp_path: Path,
) -> None:
    """Meta advertising last_step_id=2 must not land while step 1 is unreadable."""
    source_out = tmp_path / "vm" / "jobs" / str(JOB_ID)
    trial = _trial(source_out)
    _publish_step(trial, 1)
    _publish_step(trial, 2)
    store = LocalNamedObjectStore(tmp_path / "bucket")
    await LiveRelayPush(store, job_id=JOB_ID, phase=PHASE).sync(source_out)
    prefix = live_prefix(JOB_ID, PHASE)
    first = f"{prefix}task__trial/batches/00000001.jsonl"
    good = await store.read(first)
    await store.write(first, b"not json\n")

    worker_out = tmp_path / "worker"
    worker_out.mkdir()
    pull = LiveRelayPull(store, job_id=JOB_ID, phase=PHASE)
    await pull.pull(worker_out)
    assert read_meta(worker_out / "task__trial") is None

    await store.write(first, good)
    await pull.pull(worker_out)
    mirrored = read_meta(worker_out / "task__trial")
    assert mirrored is not None and mirrored.last_step_id == 2
