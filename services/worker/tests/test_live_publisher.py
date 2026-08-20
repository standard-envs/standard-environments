from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import pytest

import ge_worker.live_publisher as publisher_module
from ge_core.live_trajectory import (
    LiveStreamMeta,
    LiveStreamState,
    read_latest_step_batch,
    read_meta,
    read_steps,
    write_meta,
)
from ge_core.scrubber import Scrubber
from ge_worker.live_publisher import LiveTrialPublisher
from ge_worker.native_tail import CodexNativeTailer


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


def _native_trial(tmp_path: Path) -> tuple[Path, Path]:
    trial = tmp_path / "task__trial"
    sessions = trial / "agent" / "sessions" / "2026" / "08" / "19"
    sessions.mkdir(parents=True)
    return trial, sessions / "rollout.jsonl"


def test_publish_writes_scrubbed_recoverable_batch_and_running_meta(
    tmp_path: Path,
) -> None:
    secret = "sk-test-live-publisher-secret-123456789"
    trial, native = _native_trial(tmp_path)
    native.write_text(
        _event(
            "session_meta",
            {
                "cli_version": "1.2.3",
                "originator": "codex",
                "cwd": f"/tmp/{secret}",
            },
        )
        + "\n"
        + _event("turn_context", {"model": "gpt-5-mini"})
        + "\n"
        + _message("user", f"do not publish {secret}")
        + "\n"
        + _event(
            "event_msg",
            {
                "type": "token_count",
                "info": {"total_token_usage": {"total_tokens": 42}},
            },
        )
        + "\n"
    )
    publisher = LiveTrialPublisher(
        tailer=CodexNativeTailer(estimate_cost=lambda _model, _usage: 0.25)
    )
    job_id = uuid4()

    meta = publisher.publish(
        trial,
        job_id=job_id,
        agent_name="codex",
        scrub=Scrubber([secret]),
    )

    assert meta.state is LiveStreamState.RUNNING
    assert meta.stream_ref == f"{job_id}:task__trial"
    assert meta.last_step_id == 1
    assert meta.model_name == "gpt-5-mini"
    assert meta.total_tokens == 42
    assert meta.estimated_cost_usd == 0.25
    assert read_meta(trial) == meta
    batch = read_latest_step_batch(trial)
    assert batch is not None
    assert batch.last_step_id == 1
    assert batch.cursor.source == "agent/sessions/2026/08/19/rollout.jsonl"
    assert batch.agent_version == "1.2.3"
    assert batch.agent_extra == {
        "originator": "codex",
        "cwd": "/tmp/[redacted:openai-api-key]",
    }
    assert secret not in json.dumps(batch.model_dump())
    assert batch.steps[0]["message"] == "do not publish [redacted:openai-api-key]"


def test_unsupported_agent_is_explicit_and_never_tailed(tmp_path: Path) -> None:
    trial = tmp_path / "task__trial"
    trial.mkdir()
    publisher = LiveTrialPublisher()

    meta = publisher.publish(
        trial,
        job_id=uuid4(),
        agent_name="claude-code",
        model_name="claude-sonnet-5",
    )

    assert meta.state is LiveStreamState.UNSUPPORTED
    assert meta.agent_name == "claude-code"
    assert meta.model_name == "claude-sonnet-5"
    assert read_meta(trial) == meta
    assert publisher.active_tail_count == 0


def test_malformed_complete_native_record_degrades_categorically(
    tmp_path: Path,
) -> None:
    trial, native = _native_trial(tmp_path)
    native.write_text("not-json\n")

    meta = LiveTrialPublisher().publish(
        trial,
        job_id=uuid4(),
        agent_name="codex",
    )

    assert meta.state is LiveStreamState.DEGRADED
    assert meta.last_step_id == 0
    assert meta.detail == "native log contains malformed JSON"
    assert read_steps(trial) == []


def test_existing_stream_cannot_be_rebound_to_another_job(tmp_path: Path) -> None:
    trial, native = _native_trial(tmp_path)
    native.write_text(_message("user", "first") + "\n")
    publisher = LiveTrialPublisher()
    first_job = uuid4()
    publisher.publish(trial, job_id=first_job, agent_name="codex")

    with pytest.raises(ValueError, match="job identity changed"):
        publisher.publish(trial, job_id=uuid4(), agent_name="codex")

    meta = read_meta(trial)
    assert meta is not None
    assert meta.stream_ref == f"{first_job}:task__trial"
    assert [step["message"] for step in read_steps(trial)] == ["first"]


def test_equivalent_noncanonical_uuid_stream_ref_is_normalized(
    tmp_path: Path,
) -> None:
    trial = tmp_path / "task__trial"
    trial.mkdir()
    job_id = uuid4()
    write_meta(
        trial,
        LiveStreamMeta(
            stream_ref=f"{str(job_id).upper()}:{trial.name}",
            trial_name=trial.name,
            agent_name="codex",
            state=LiveStreamState.RUNNING,
        ),
    )

    meta = LiveTrialPublisher().publish_degraded(
        trial,
        job_id=job_id,
        agent_name="codex",
        detail="preview unavailable",
    )

    assert meta is not None
    assert meta.stream_ref == f"{job_id}:{trial.name}"


def test_meta_failure_recovers_from_durable_batch_without_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trial, native = _native_trial(tmp_path)
    native.write_text(
        _event(
            "session_meta",
            {"cli_version": "1.2.3", "originator": "codex", "cwd": "/workspace"},
        )
        + "\n"
        + _message("user", "first", timestamp="t1")
        + "\n"
    )
    publisher = LiveTrialPublisher()
    job_id = uuid4()
    original_write_meta = publisher_module.write_meta

    monkeypatch.setattr(
        publisher_module,
        "write_meta",
        lambda _trial, _meta: (_ for _ in ()).throw(OSError("meta fsync failed")),
    )
    with pytest.raises(OSError, match="meta fsync failed"):
        publisher.publish(trial, job_id=job_id, agent_name="codex")
    first_batch = read_latest_step_batch(trial)
    assert first_batch is not None and first_batch.last_step_id == 1

    monkeypatch.setattr(publisher_module, "write_meta", original_write_meta)
    with native.open("a") as stream:
        stream.write(_message("user", "second", timestamp="t2") + "\n")
    recovered = LiveTrialPublisher().publish(
        trial,
        job_id=job_id,
        agent_name="codex",
    )

    assert recovered.last_step_id == 2
    assert [step["message"] for step in read_steps(trial)] == ["first", "second"]
    recovered_batch = read_latest_step_batch(trial)
    assert recovered_batch is not None
    assert recovered_batch.agent_version == "1.2.3"
    assert recovered_batch.agent_extra == {"originator": "codex", "cwd": "/workspace"}


def test_batch_survives_meta_crash_without_becoming_rebindable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trial, native = _native_trial(tmp_path)
    native.write_text(_message("user", "belongs to A") + "\n")
    publisher = LiveTrialPublisher()
    job_a = uuid4()
    monkeypatch.setattr(
        publisher_module,
        "write_meta",
        lambda _trial, _meta: (_ for _ in ()).throw(OSError("meta fsync failed")),
    )

    with pytest.raises(OSError, match="meta fsync failed"):
        publisher.publish(trial, job_id=job_a, agent_name="codex")
    batch = read_latest_step_batch(trial)
    assert batch is not None and batch.stream_ref == f"{job_a}:task__trial"

    with pytest.raises(ValueError, match="batch job identity changed"):
        LiveTrialPublisher().publish(
            trial,
            job_id=uuid4(),
            agent_name="codex",
        )
    assert read_latest_step_batch(trial) == batch


def test_batch_failure_evicts_speculative_projector_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trial, native = _native_trial(tmp_path)
    native.write_text(_message("user", "retry me") + "\n")
    publisher = LiveTrialPublisher()
    original_append = publisher_module.append_step_batch
    failed = False

    def fail_once(*args, **kwargs) -> None:
        nonlocal failed
        if not failed:
            failed = True
            raise OSError("batch fsync failed")
        original_append(*args, **kwargs)

    monkeypatch.setattr(publisher_module, "append_step_batch", fail_once)
    with pytest.raises(OSError, match="batch fsync failed"):
        publisher.publish(trial, job_id=uuid4(), agent_name="codex")
    assert read_latest_step_batch(trial) is None

    recovered = publisher.publish(trial, job_id=uuid4(), agent_name="codex")

    assert recovered.last_step_id == 1
    assert [step["message"] for step in read_steps(trial)] == ["retry me"]


def test_invalid_scrubber_output_cannot_advance_the_durable_cursor(
    tmp_path: Path,
) -> None:
    trial, native = _native_trial(tmp_path)
    native.write_text(_message("user", "keep me") + "\n")
    publisher = LiveTrialPublisher()

    with pytest.raises(ValueError, match="scrubber returned an invalid preview step"):
        publisher.publish(
            trial,
            job_id=uuid4(),
            agent_name="codex",
            scrub=lambda _value: "[]",
        )
    assert read_latest_step_batch(trial) is None

    recovered = publisher.publish(trial, job_id=uuid4(), agent_name="codex")
    assert recovered.last_step_id == 1
    assert [step["message"] for step in read_steps(trial)] == ["keep me"]


def test_float_step_id_cannot_advance_a_cursor_and_disappear_from_reads(
    tmp_path: Path,
) -> None:
    trial, native = _native_trial(tmp_path)
    native.write_text(_message("user", "keep integer identity") + "\n")
    publisher = LiveTrialPublisher()

    def float_step_id(value: str) -> str:
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return value
        if isinstance(parsed, dict) and "step_id" in parsed:
            parsed["step_id"] = 1.0
            return json.dumps(parsed)
        return value

    with pytest.raises(ValueError, match="invalid preview step"):
        publisher.publish(
            trial,
            job_id=uuid4(),
            agent_name="codex",
            scrub=float_step_id,
        )
    assert read_latest_step_batch(trial) is None

    recovered = publisher.publish(trial, job_id=uuid4(), agent_name="codex")
    assert recovered.last_step_id == 1
    assert [step["step_id"] for step in read_steps(trial)] == [1]


def test_concurrent_publishers_cannot_append_the_same_steps_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trial, native = _native_trial(tmp_path)
    native.write_text(_message("user", "publish once") + "\n")
    (trial / ".ge-live").mkdir(mode=0o700)
    (trial / ".ge-live" / "steps.jsonl").touch(mode=0o600)
    original_append = publisher_module.append_step_batch
    both_ready = threading.Barrier(2)

    def synchronized_append(*args, **kwargs):
        both_ready.wait(timeout=2)
        return original_append(*args, **kwargs)

    monkeypatch.setattr(publisher_module, "append_step_batch", synchronized_append)
    job_id = uuid4()

    def publish():
        return LiveTrialPublisher().publish(trial, job_id=job_id, agent_name="codex")

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(publish) for _ in range(2)]
        outcomes = []
        for future in futures:
            try:
                outcomes.append(future.result(timeout=3))
            except ValueError:
                outcomes.append(None)

    assert sum(outcome is not None for outcome in outcomes) == 1
    assert [step["message"] for step in read_steps(trial)] == ["publish once"]
