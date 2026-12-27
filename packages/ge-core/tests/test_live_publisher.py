from __future__ import annotations

import fcntl
import json
import math
import os
import stat
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from typing import Any
from unittest.mock import ANY
from uuid import uuid4

import pytest
from live_stop_support import STOPS, stopped_log, stored_fold, unstamped

import ge_core.live.native_tail as native_tail_module
import ge_core.live.publisher as publisher_module
import ge_core.live_trajectory as live_trajectory_module
from ge_cli_core.scrubber import Scrubber
from ge_core.live.native_tail import CodexNativeTailer, TailLimitError
from ge_core.live.publisher import LiveTrialPublisher
from ge_core.live_trajectory import (
    LiveStreamMeta,
    LiveStreamState,
    read_authoritative,
    read_latest_step_batch,
    read_meta,
    read_steps,
    write_meta,
)

pytestmark = pytest.mark.usefixtures("private_umask")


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


def _authoritative_trajectory(trial: Path, payload: dict) -> Path:
    agent = trial / "agent"
    agent.mkdir(parents=True, exist_ok=True)
    source = agent / "trajectory.json"
    source.write_text(json.dumps(payload))
    return source


def test_terminal_publication_scrubs_and_seals_authoritative_trajectory(
    tmp_path: Path,
) -> None:
    secret = "sk-test-terminal-publisher-secret-123456789"
    trial, native = _native_trial(tmp_path)
    native.write_text(_message("assistant", "preview") + "\n")
    publisher = LiveTrialPublisher()
    job_id = uuid4()
    trial_id = uuid4()
    publisher.publish(trial, job_id=job_id, agent_name="codex")
    _authoritative_trajectory(
        trial,
        {
            "steps": [{"message": f"authoritative {secret}"}],
            "final_metrics": {"total_cost_usd": 0.75},
            "refresh_token": "opaque-renewable-value",
        },
    )
    # Harbor 0.21 makes mounted trial/agent directories writable so its
    # container can publish the terminal trajectory. File authority remains
    # strict; the surrounding directories must match the pinned runtime mode.
    trial.chmod(0o777)
    (trial / "agent").chmod(0o777)

    meta = publisher.publish_terminal(
        trial,
        job_id=job_id,
        state=LiveStreamState.COMPLETE,
        trial_id=trial_id,
        scrub=Scrubber([secret]),
    )

    assert meta.state is LiveStreamState.COMPLETE
    assert meta.trial_id == trial_id
    assert meta.estimated_cost_usd == 0.75
    authoritative = read_authoritative(trial, stream_ref=meta.stream_ref)
    assert authoritative == {
        "steps": [{"message": "authoritative [redacted:openai-api-key]"}],
        "final_metrics": {"total_cost_usd": 0.75},
        "refresh_token": "[redacted:keyed-secret]",
    }
    assert meta.authoritative_trajectory == authoritative
    assert publisher.active_tail_count == 0


def test_terminal_publication_is_idempotent_and_rejects_divergent_identity(
    tmp_path: Path,
) -> None:
    trial, _native = _native_trial(tmp_path)
    source = _authoritative_trajectory(
        trial, {"steps": [{"message": "first terminal result"}]}
    )
    publisher = LiveTrialPublisher()
    job_id = uuid4()
    trial_id = uuid4()

    sealed = publisher.publish_terminal(
        trial,
        job_id=job_id,
        state=LiveStreamState.COMPLETE,
        trial_id=trial_id,
    )
    source.write_text(json.dumps({"steps": [{"message": "later mutation"}]}))

    repeated = publisher.publish_terminal(
        trial,
        job_id=job_id,
        state=LiveStreamState.COMPLETE,
        trial_id=trial_id,
    )

    assert repeated == sealed
    assert read_authoritative(trial, stream_ref=sealed.stream_ref) == {
        "steps": [{"message": "first terminal result"}]
    }
    with pytest.raises(ValueError, match="terminal publication identity changed"):
        publisher.publish_terminal(
            trial,
            job_id=job_id,
            state=LiveStreamState.FAILED,
            trial_id=trial_id,
        )
    with pytest.raises(ValueError, match="terminal publication identity changed"):
        publisher.publish_terminal(
            trial,
            job_id=job_id,
            state=LiveStreamState.COMPLETE,
            trial_id=uuid4(),
        )


def test_terminal_seal_waits_for_inflight_batch_and_blocks_later_batches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trial, native = _native_trial(tmp_path)
    native.write_text(_message("user", "first") + "\n")
    publisher = LiveTrialPublisher()
    job_id = uuid4()
    publisher.publish(trial, job_id=job_id, agent_name="codex")
    _authoritative_trajectory(trial, {"steps": [{"message": "final"}]})
    with native.open("a") as stream:
        stream.write(_message("user", "before terminal") + "\n")

    original_append = publisher_module.append_step_batch
    append_ready = threading.Event()
    release_append = threading.Event()

    def delayed_append(path, batch):
        append_ready.set()
        assert release_append.wait(timeout=2)
        return original_append(path, batch)

    monkeypatch.setattr(publisher_module, "append_step_batch", delayed_append)
    with ThreadPoolExecutor(max_workers=2) as pool:
        running = pool.submit(
            publisher.publish,
            trial,
            job_id=job_id,
            agent_name="codex",
        )
        assert append_ready.wait(timeout=2)
        terminal = pool.submit(
            publisher.publish_terminal,
            trial,
            job_id=job_id,
            state=LiveStreamState.COMPLETE,
            trial_id=uuid4(),
        )
        assert not terminal.done()
        release_append.set()
        assert running.result(timeout=2).state is LiveStreamState.RUNNING
        terminal_meta = terminal.result(timeout=2)

    assert terminal_meta.state is LiveStreamState.COMPLETE
    assert terminal_meta.last_step_id == 2
    assert [step["step_id"] for step in read_steps(trial)] == [1, 2]

    with native.open("a") as stream:
        stream.write(_message("user", "after terminal") + "\n")
    repeated = publisher.publish(trial, job_id=job_id, agent_name="codex")

    assert repeated.state is LiveStreamState.COMPLETE
    assert [step["step_id"] for step in read_steps(trial)] == [1, 2]


@pytest.mark.parametrize("unsafe_kind", ["symlink", "hardlink", "writable"])
def test_unsafe_authoritative_source_never_reaches_live_storage(
    tmp_path: Path, unsafe_kind: str
) -> None:
    trial, native = _native_trial(tmp_path)
    native.write_text(_message("assistant", "preview") + "\n")
    publisher = LiveTrialPublisher()
    job_id = uuid4()
    publisher.publish(trial, job_id=job_id, agent_name="codex")
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({"steps": [{"message": "outside-secret"}]}))
    source = trial / "agent" / "trajectory.json"
    if unsafe_kind == "symlink":
        source.symlink_to(outside)
    elif unsafe_kind == "hardlink":
        os.link(outside, source)
    else:
        source.write_text(outside.read_text())
        source.chmod(0o666)

    meta = publisher.publish_terminal(
        trial,
        job_id=job_id,
        state=LiveStreamState.FAILED,
        trial_id=uuid4(),
    )

    assert meta.state is LiveStreamState.FAILED
    assert meta.detail == "authoritative trajectory is unavailable"
    assert read_authoritative(trial, stream_ref=meta.stream_ref) is None
    assert "outside-secret" not in json.dumps(meta.model_dump(mode="json"))
    if unsafe_kind != "writable":
        assert stat.S_IMODE(outside.stat().st_mode) == 0o644


def test_terminal_scrub_failure_is_categorical_and_still_seals_stream(
    tmp_path: Path,
) -> None:
    trial, native = _native_trial(tmp_path)
    native.write_text(_message("assistant", "preview") + "\n")
    publisher = LiveTrialPublisher()
    job_id = uuid4()
    publisher.publish(trial, job_id=job_id, agent_name="codex")
    _authoritative_trajectory(trial, {"steps": [{"message": "secret"}]})

    def broken_scrubber(_value: str) -> str:
        raise RuntimeError("must not escape")

    meta = publisher.publish_terminal(
        trial,
        job_id=job_id,
        state=LiveStreamState.COMPLETE,
        trial_id=uuid4(),
        scrub=broken_scrubber,
    )

    assert meta.state is LiveStreamState.COMPLETE
    assert meta.detail == "authoritative trajectory is unavailable"
    assert read_authoritative(trial, stream_ref=meta.stream_ref) is None
    assert read_meta(trial) == meta.model_copy(
        update={"authoritative_trajectory": None}
    )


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


def test_a_huge_mcp_result_is_published_whole_and_advances_the_fenced_cursor(
    tmp_path: Path,
) -> None:
    """A huge MCP result is published whole and the fenced cursor moves past it."""
    trial, native = _native_trial(tmp_path)
    call = _event(
        "response_item",
        {
            "type": "function_call",
            "call_id": "mcp-1",
            "name": "read_document",
            "arguments": '{"path":"report.xml"}',
        },
    )
    oversized = _event(
        "event_msg",
        {
            "type": "mcp_tool_call_end",
            "call_id": "mcp-1",
            "invocation": {
                "server": "files",
                "tool": "read_document",
                "arguments": {"path": "report.xml"},
            },
            "duration": {"secs": 0, "nanos": 3313167},
            "result": {
                "Ok": {
                    "content": [{"type": "text", "text": "x" * 3_145_728}],
                    "isError": False,
                }
            },
        },
    )
    later = _message("user", "continue after omission", timestamp="t2")
    native.write_text(f"{call}\n{oversized}\n{later}\n")

    publisher = LiveTrialPublisher()
    job_id = uuid4()
    for _ in range(8):  # one 1 MiB read per poll carries the line across polls
        meta = publisher.publish(trial, job_id=job_id, agent_name="codex")

    assert meta.state is LiveStreamState.RUNNING
    assert meta.last_step_id == 2
    steps = read_steps(trial)
    assert steps[0]["tool_calls"][0]["function_name"] == "read_document"
    assert steps[0]["observation"]["results"][0]["content"] == "x" * 3_145_728
    assert steps[1]["message"] == "continue after omission"
    batch = read_latest_step_batch(trial)
    assert batch is not None
    assert batch.cursor.offset == native.stat().st_size


def test_default_publisher_prices_known_model_usage(tmp_path: Path) -> None:
    trial, native = _native_trial(tmp_path)
    native.write_text(
        _event("turn_context", {"model": "gpt-5-mini"})
        + "\n"
        + _event(
            "event_msg",
            {
                "type": "token_count",
                "info": {
                    "total_token_usage": {
                        "input_tokens": 1_900,
                        "cached_input_tokens": 1_500,
                        "output_tokens": 180,
                        "total_tokens": 2_080,
                    }
                },
            },
        )
        + "\n"
    )

    meta = LiveTrialPublisher().publish(
        trial,
        job_id=uuid4(),
        agent_name="codex",
    )

    assert meta.estimated_cost_usd is not None
    assert meta.estimated_cost_usd > 0
    assert math.isfinite(meta.estimated_cost_usd)


def _raw_trial(tmp_path: Path, *, agent: str = "terminus-2") -> tuple[Path, Path]:
    trial = tmp_path / "task__trial"
    (trial / "agent").mkdir(parents=True)
    return trial, trial / "agent" / f"{agent}.txt"


def test_agent_without_a_projector_waits_for_its_transcript_then_streams_it(
    tmp_path: Path,
) -> None:
    secret = "sk-test-raw-transcript-publisher-123456789"
    trial, transcript = _raw_trial(tmp_path)
    publisher = LiveTrialPublisher()
    job_id = uuid4()

    def publish() -> LiveStreamMeta:
        return publisher.publish(
            trial,
            job_id=job_id,
            agent_name="terminus-2",
            model_name="claude-sonnet-5",
            scrub=Scrubber([secret]),
        )

    waiting = publish()
    assert waiting.state is LiveStreamState.RUNNING
    assert waiting.agent_name == "terminus-2"
    assert waiting.model_name == "claude-sonnet-5"
    assert waiting.last_step_id == 0
    assert read_meta(trial) == waiting
    assert read_steps(trial) == []
    assert read_latest_step_batch(trial) is None

    transcript.write_text(f"thinking about {secret}")
    first = publish()
    assert first.state is LiveStreamState.RUNNING
    assert first.last_step_id == 1
    assert first.model_name == "claude-sonnet-5"
    assert first.estimated_cost_usd is None
    assert first.total_tokens is None
    batch = read_latest_step_batch(trial)
    assert batch is not None
    assert batch.cursor.source == "agent/terminus-2.txt"
    assert batch.agent_version is None
    assert batch.agent_extra == {}
    assert secret not in json.dumps(batch.model_dump())

    with transcript.open("a") as stream:
        stream.write(" and then acting")
    second = publish()

    assert second.last_step_id == 2
    assert read_steps(trial) == [
        {
            "step_id": 1,
            "timestamp": ANY,
            "source": "agent",
            "message": "thinking about [redacted:openai-api-key]",
        },
        {
            "step_id": 2,
            "timestamp": ANY,
            "source": "agent",
            "message": " and then acting",
        },
    ]


def test_raw_transcript_survives_a_publisher_restart_without_replay(
    tmp_path: Path,
) -> None:
    trial, transcript = _raw_trial(tmp_path)
    transcript.write_text("published before the crash")
    job_id = uuid4()
    LiveTrialPublisher().publish(trial, job_id=job_id, agent_name="terminus-2")
    with transcript.open("a") as stream:
        stream.write(" and this came after")

    recovered = LiveTrialPublisher().publish(
        trial, job_id=job_id, agent_name="terminus-2"
    )

    assert recovered.last_step_id == 2
    assert [step["message"] for step in read_steps(trial)] == [
        "published before the crash",
        " and this came after",
    ]


_GOOSE_FIXTURE = Path(__file__).parent / "fixtures" / "goose-1.49-stream.jsonl"


def test_goose_agent_streams_folded_steps_not_raw_json_lines(tmp_path: Path) -> None:
    """Registry selection (181): goose gets folded ATIF steps, not raw JSON.

    A turn only leaves the live preview once the *next* turn's message id
    proves it is finished, so the fixture's trailing turn stays pending until
    another turn (or the sealed trajectory, at completion) confirms it.
    """
    trial, transcript = _raw_trial(tmp_path, agent="goose")
    lines = _GOOSE_FIXTURE.read_text().splitlines()
    publisher = LiveTrialPublisher()
    job_id = uuid4()

    # Everything up to (not including) the final turn: the first turn's tool
    # calls and responses are all present, but nothing has signalled it is
    # over yet, so it must not appear as a step (folding, not line-echoing).
    transcript.write_text("\n".join(lines[:-1]) + "\n")
    mid = publisher.publish(trial, job_id=job_id, agent_name="goose")
    assert mid.state is LiveStreamState.RUNNING
    mid_steps = read_steps(trial)
    assert all("{" not in step["message"] for step in mid_steps if step["message"])
    assert [step["source"] for step in mid_steps] == ["system"] * len(mid_steps)

    # The final turn's message id arrives: that alone proves the first turn
    # is complete and flushes it, folded, as one step.
    with transcript.open("a") as stream:
        stream.write(lines[-1] + "\n")
    final = publisher.publish(trial, job_id=job_id, agent_name="goose")
    final_steps = read_steps(trial)
    assert final.last_step_id == len(final_steps)
    turn = final_steps[-1]
    assert turn["source"] == "agent"
    assert "understanding the task" in turn["message"]
    assert "I'll start by exploring the workspace" in turn["message"]
    assert [call["function_name"] for call in turn["tool_calls"]] == [
        "filesystem_server__list_files",
        "filesystem_server__search_files",
        "filesystem_server__search_files",
    ]
    results = {
        r["source_call_id"]: r["content"] for r in turn["observation"]["results"]
    }
    assert results["call_f6284d1f9a3e4e9c95d50492"].startswith("[tool error] ")
    assert "permission denied" in results["call_f6284d1f9a3e4e9c95d50492"]

    batch = read_latest_step_batch(trial)
    assert batch is not None
    assert batch.model_name == "openrouter/inclusionai/ling-3.0-flash-fin:free"


def test_goose_publisher_restart_resumes_without_replaying_folded_steps(
    tmp_path: Path,
) -> None:
    trial, transcript = _raw_trial(tmp_path, agent="goose")
    lines = _GOOSE_FIXTURE.read_text().splitlines()
    transcript.write_text("\n".join(lines) + "\n")
    job_id = uuid4()
    LiveTrialPublisher().publish(trial, job_id=job_id, agent_name="goose")
    before = read_steps(trial)

    recovered = LiveTrialPublisher().publish(trial, job_id=job_id, agent_name="goose")

    assert recovered.last_step_id == len(before)
    assert read_steps(trial) == before


def test_goose_restart_mid_turn_neither_duplicates_nor_drops_banner_steps(
    tmp_path: Path,
) -> None:
    """A goose turn boundary both closes the old turn and opens the next,
    unlike Codex's separate boundary events (181) -- restarting while a
    banner line's own step is the most recent commit, or while the first
    turn is still mid-accumulation, must not replay or skip anything."""
    trial, transcript = _raw_trial(tmp_path, agent="goose")
    lines = _GOOSE_FIXTURE.read_text().splitlines()
    job_id = uuid4()

    # Cut off partway through the first turn's thinking deltas: no turn has
    # flushed yet, only the five banner lines have their own committed steps.
    transcript.write_text("\n".join(lines[:9]) + "\n")
    partial = LiveTrialPublisher().publish(trial, job_id=job_id, agent_name="goose")
    assert partial.last_step_id == 5
    assert len(read_steps(trial)) == 5

    with transcript.open("a") as stream:
        stream.write("\n".join(lines[9:]) + "\n")
    recovered = LiveTrialPublisher().publish(trial, job_id=job_id, agent_name="goose")

    steps = read_steps(trial)
    assert recovered.last_step_id == len(steps) == 6
    banner_messages = [step["message"] for step in steps[:5]]
    assert banner_messages[0] == "Loading recipe: harbor-task"
    assert banner_messages[1] == "Description: harbor task recipe"
    assert "new session" in banner_messages[2]
    assert banner_messages[3] == "   \\____)    20260905_1 · /app"
    assert banner_messages[4] == "     L L     goose is ready"
    assert "understanding the task" in steps[5]["message"]

    idempotent = LiveTrialPublisher().publish(trial, job_id=job_id, agent_name="goose")
    assert idempotent.last_step_id == 6
    assert read_steps(trial) == steps


def test_verifier_transition_waits_for_split_utf8_agent_output(tmp_path: Path) -> None:
    trial, transcript = _raw_trial(tmp_path)
    transcript.write_text("agent output")
    publisher = LiveTrialPublisher()
    job_id = uuid4()
    publisher.publish(trial, job_id=job_id, agent_name="terminus-2")
    verifier = trial / "verifier"
    verifier.mkdir()
    (verifier / "test-stdout.txt").write_text("verifier output\n")
    encoded = "€".encode()
    with transcript.open("ab") as stream:
        stream.write(encoded[:1])

    publisher.publish(trial, job_id=job_id, agent_name="terminus-2")

    partial = read_latest_step_batch(trial)
    assert partial is not None
    assert partial.cursor.source == "agent/terminus-2.txt"
    assert [step["message"] for step in read_steps(trial)] == ["agent output"]

    with transcript.open("ab") as stream:
        stream.write(encoded[1:])
    publisher.publish(trial, job_id=job_id, agent_name="terminus-2")
    publisher.publish(trial, job_id=job_id, agent_name="terminus-2")

    assert [step["message"] for step in read_steps(trial)] == [
        "agent output",
        "€",
        "Verifier started.",
        "verifier output\n",
    ]


@pytest.mark.parametrize("stop", STOPS)
def test_the_verifier_hand_off_first_shows_the_steps_the_stored_fold_has(
    tmp_path: Path, stop: str
) -> None:
    """Once verifier output exists the agent phase is over, so the steps the stored fold
    has for the agent's bytes come first, whatever the tail still held."""
    agent, log_name, body = stopped_log(stop)
    trial, transcript = _raw_trial(tmp_path, agent=Path(log_name).stem)
    transcript.write_bytes(body)
    publisher = LiveTrialPublisher()
    job_id = uuid4()
    publisher.drain(trial, job_id=job_id, agent_name=agent)
    verifier = trial / "verifier"
    verifier.mkdir()
    (verifier / "test-stdout.txt").write_text("done\n")

    publisher.drain(trial, job_id=job_id, agent_name=agent)

    steps = read_steps(trial)
    started = [step["message"] for step in steps].index("Verifier started.")
    fold = stored_fold(agent, body)
    assert fold.steps
    assert [unstamped(s) for s in steps[:started]] == [unstamped(s) for s in fold.steps]
    batch = read_latest_step_batch(trial)
    assert batch is not None and batch.total_tokens == fold.total_tokens


def test_verifier_stdout_and_judge_attempt_status_follow_the_agent_stream(
    tmp_path: Path,
) -> None:
    secret = "sk-verifier-stream-secret-123456789"
    trial, transcript = _raw_trial(tmp_path)
    transcript.write_text("agent started")
    publisher = LiveTrialPublisher()
    job_id = uuid4()
    publisher.publish(
        trial,
        job_id=job_id,
        agent_name="terminus-2",
        scrub=Scrubber([secret]),
    )
    with transcript.open("a") as stream:
        stream.write(" and finished")
    verifier = trial / "verifier"
    verifier.mkdir()
    stdout = verifier / "test-stdout.txt"
    stdout.write_text(f"grading {secret}\n")
    (verifier / "reward-details.json").write_text(
        json.dumps(
            {
                "quality": {
                    "kind": "llm",
                    "status": "errored",
                    "attempts": 1,
                }
            }
        )
    )

    drained = publisher.publish(
        trial,
        job_id=job_id,
        agent_name="terminus-2",
        scrub=Scrubber([secret]),
    )
    graded = publisher.publish(
        trial,
        job_id=job_id,
        agent_name="terminus-2",
        scrub=Scrubber([secret]),
    )
    (verifier / "reward-details.json").write_text(
        json.dumps(
            {
                "quality": {
                    "kind": "llm",
                    "status": "scored",
                    "attempts": 3,
                }
            }
        )
    )
    recovered = publisher.publish(
        trial,
        job_id=job_id,
        agent_name="terminus-2",
        scrub=Scrubber([secret]),
    )

    assert drained.last_step_id == 2
    assert graded.last_step_id == 5
    assert recovered.last_step_id == 6
    assert read_steps(trial) == [
        {
            "step_id": 1,
            "timestamp": ANY,
            "source": "agent",
            "message": "agent started",
        },
        {
            "step_id": 2,
            "timestamp": ANY,
            "source": "agent",
            "message": " and finished",
        },
        {
            "step_id": 3,
            "timestamp": ANY,
            "source": "system",
            "message": "Verifier started.",
            "extra": {
                "phase": "verifier",
                "status": "running",
                "kind": "phase",
            },
        },
        {
            "step_id": 4,
            "timestamp": ANY,
            "source": "system",
            "message": "grading [redacted:openai-api-key]\n",
            "extra": {
                "phase": "verifier",
                "status": "running",
                "channel": "stdout",
            },
        },
        {
            "step_id": 5,
            "timestamp": None,
            "source": "system",
            "message": "Judge quality errored after 1 attempt (0 retries).",
            "extra": {
                "phase": "verifier",
                "status": "errored",
                "kind": "judge_attempts",
                "attempts": 1,
                "retries": 0,
            },
        },
        {
            "step_id": 6,
            "timestamp": None,
            "source": "system",
            "message": "Judge quality scored after 3 attempts (2 retries).",
            "extra": {
                "phase": "verifier",
                "status": "scored",
                "kind": "judge_attempts",
                "attempts": 3,
                "retries": 2,
            },
        },
    ]
    batch = read_latest_step_batch(trial)
    assert batch is not None
    assert batch.cursor.source == "verifier/test-stdout.txt"
    assert secret not in json.dumps(batch.model_dump())

    restarted = LiveTrialPublisher().publish(
        trial,
        job_id=job_id,
        agent_name="terminus-2",
        scrub=Scrubber([secret]),
    )

    assert restarted.last_step_id == 6
    assert len(read_steps(trial)) == 6


def test_judge_snapshot_waits_until_preceding_verifier_stdout_is_published(
    tmp_path: Path,
) -> None:
    trial, transcript = _raw_trial(tmp_path)
    transcript.write_text("agent complete")
    publisher = LiveTrialPublisher()
    job_id = uuid4()
    publisher.publish(trial, job_id=job_id, agent_name="terminus-2")
    verifier = trial / "verifier"
    verifier.mkdir()
    chunk = native_tail_module.MAX_RAW_BYTES_PER_POLL
    stdout_payload = "a" * chunk + "b" * chunk + "tail"
    (verifier / "test-stdout.txt").write_text(stdout_payload)
    (verifier / "reward-details.json").write_text(
        json.dumps({"quality": {"kind": "llm", "status": "scored", "attempts": 1}})
    )

    publisher.publish(trial, job_id=job_id, agent_name="terminus-2")
    publisher.publish(trial, job_id=job_id, agent_name="terminus-2")

    before_eof = read_steps(trial)
    assert not any(
        step.get("extra", {}).get("kind") == "judge_attempts" for step in before_eof
    )

    publisher.publish(trial, job_id=job_id, agent_name="terminus-2")

    verifier_steps = [
        step
        for step in read_steps(trial)
        if step.get("extra", {}).get("channel") == "stdout"
    ]
    assert "".join(step["message"] for step in verifier_steps) == stdout_payload
    steps = read_steps(trial)
    assert steps[-1]["message"] == "Judge quality scored after 1 attempt (0 retries)."


def test_cumulative_judge_snapshots_emit_only_new_or_changed_entries(
    tmp_path: Path,
) -> None:
    trial, transcript = _raw_trial(tmp_path)
    transcript.write_text("agent complete")
    publisher = LiveTrialPublisher()
    job_id = uuid4()
    publisher.publish(trial, job_id=job_id, agent_name="terminus-2")
    verifier = trial / "verifier"
    verifier.mkdir()
    (verifier / "test-stdout.txt").write_text("done\n")
    details = verifier / "reward-details.json"
    details.write_text(
        json.dumps({"quality": {"kind": "llm", "status": "errored", "attempts": 1}})
    )
    publisher.publish(trial, job_id=job_id, agent_name="terminus-2")
    details.write_text(
        json.dumps(
            {
                "quality": {"kind": "llm", "status": "errored", "attempts": 1},
                "safety": {"kind": "agent", "status": "scored", "attempts": 1},
            }
        )
    )
    publisher.publish(trial, job_id=job_id, agent_name="terminus-2")
    details.write_text(
        json.dumps(
            {
                "quality": {"kind": "llm", "status": "scored", "attempts": 2},
                "safety": {"kind": "agent", "status": "scored", "attempts": 1},
            }
        )
    )
    publisher.publish(trial, job_id=job_id, agent_name="terminus-2")

    judge_messages = [
        step["message"]
        for step in read_steps(trial)
        if step.get("extra", {}).get("kind") == "judge_attempts"
    ]
    assert judge_messages == [
        "Judge quality errored after 1 attempt (0 retries).",
        "Judge safety scored after 1 attempt (0 retries).",
        "Judge quality scored after 2 attempts (1 retry).",
    ]


def test_judge_snapshot_rechecks_stdout_after_snapshot_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trial, transcript = _raw_trial(tmp_path)
    transcript.write_text("agent complete")
    publisher = LiveTrialPublisher()
    job_id = uuid4()
    publisher.publish(trial, job_id=job_id, agent_name="terminus-2")
    verifier = trial / "verifier"
    verifier.mkdir()
    stdout = verifier / "test-stdout.txt"
    stdout.write_text("before snapshot\n")
    details = verifier / "reward-details.json"
    details.write_text(
        json.dumps({"quality": {"kind": "llm", "status": "errored", "attempts": 1}})
    )
    original_read = publisher_module._read_verifier_details
    raced = False

    def read_during_append(path: Path):
        nonlocal raced
        snapshot = original_read(path)
        if not raced:
            raced = True
            with stdout.open("a") as stream:
                stream.write("before updated snapshot\n")
            details.write_text(
                json.dumps(
                    {
                        "quality": {
                            "kind": "llm",
                            "status": "scored",
                            "attempts": 2,
                        }
                    }
                )
            )
        return snapshot

    monkeypatch.setattr(publisher_module, "_read_verifier_details", read_during_append)

    publisher.publish(trial, job_id=job_id, agent_name="terminus-2")
    assert not any(
        step.get("extra", {}).get("kind") == "judge_attempts"
        for step in read_steps(trial)
    )

    publisher.publish(trial, job_id=job_id, agent_name="terminus-2")

    verifier_output = [
        step["message"]
        for step in read_steps(trial)
        if step.get("extra", {}).get("channel") == "stdout"
    ]
    assert verifier_output == ["before snapshot\n", "before updated snapshot\n"]
    assert read_steps(trial)[-1]["message"] == (
        "Judge quality scored after 2 attempts (1 retry)."
    )


def test_terminal_drain_retries_a_fence_rejected_no_progress_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trial, transcript = _raw_trial(tmp_path)
    transcript.write_text("agent complete")
    publisher = LiveTrialPublisher()
    job_id = uuid4()
    publisher.publish(trial, job_id=job_id, agent_name="terminus-2")
    verifier = trial / "verifier"
    verifier.mkdir()
    stdout = verifier / "test-stdout.txt"
    stdout.write_text("before drain\n")
    publisher.publish(trial, job_id=job_id, agent_name="terminus-2")
    details = verifier / "reward-details.json"
    details.write_text(
        json.dumps({"quality": {"kind": "llm", "status": "scored", "attempts": 1}})
    )
    original_read = publisher_module._read_verifier_details
    raced = False

    def read_during_append(path: Path):
        nonlocal raced
        snapshot = original_read(path)
        if not raced:
            raced = True
            with stdout.open("a") as stream:
                stream.write("appended during snapshot\n")
        return snapshot

    monkeypatch.setattr(publisher_module, "_read_verifier_details", read_during_append)

    publisher.drain(trial, job_id=job_id, agent_name="terminus-2")
    publisher.publish_terminal(
        trial,
        job_id=job_id,
        state=LiveStreamState.COMPLETE,
        trial_id=uuid4(),
    )

    verifier_output = [
        step["message"]
        for step in read_steps(trial)
        if step.get("extra", {}).get("channel") == "stdout"
    ]
    assert verifier_output == ["before drain\n", "appended during snapshot\n"]
    assert read_steps(trial)[-1]["message"] == (
        "Judge quality scored after 1 attempt (0 retries)."
    )


def test_duplicate_judge_components_keep_identity_when_snapshot_order_changes(
    tmp_path: Path,
) -> None:
    def component(criterion_id: str, status: str, attempts: int) -> dict:
        return {
            "kind": "llm",
            "status": status,
            "attempts": attempts,
            "judge": {"model": "openai/gpt-5-mini", "mode": "batched"},
            "criteria": [
                {
                    "id": criterion_id,
                    "name": criterion_id,
                    "weight": 1.0,
                    "description": f"criterion {criterion_id}",
                    "value": 1.0,
                    "reasoning": "mutable output",
                }
            ],
        }

    trial, transcript = _raw_trial(tmp_path)
    transcript.write_text("agent complete")
    publisher = LiveTrialPublisher()
    job_id = uuid4()
    publisher.publish(trial, job_id=job_id, agent_name="terminus-2")
    verifier = trial / "verifier"
    verifier.mkdir()
    (verifier / "test-stdout.txt").write_text("done\n")
    details = verifier / "reward-details.json"
    details.write_text(
        json.dumps(
            {
                "quality": [
                    component("criterion-b", "errored", 1),
                    component("criterion-a", "scored", 1),
                ]
            }
        )
    )
    publisher.publish(trial, job_id=job_id, agent_name="terminus-2")
    details.write_text(
        json.dumps(
            {
                "quality": [
                    component("criterion-a", "scored", 1),
                    component("criterion-b", "errored", 1),
                ]
            }
        )
    )
    publisher.publish(trial, job_id=job_id, agent_name="terminus-2")
    details.write_text(
        json.dumps(
            {
                "quality": [
                    component("criterion-a", "scored", 1),
                    component("criterion-b", "scored", 2),
                ]
            }
        )
    )
    publisher.publish(trial, job_id=job_id, agent_name="terminus-2")

    judge_messages = [
        step["message"]
        for step in read_steps(trial)
        if step.get("extra", {}).get("kind") == "judge_attempts"
    ]
    assert judge_messages == [
        "Judge quality[1] errored after 1 attempt (0 retries).",
        "Judge quality[2] scored after 1 attempt (0 retries).",
        "Judge quality[2] scored after 2 attempts (1 retry).",
    ]


def test_identical_judge_components_retain_multiplicity_across_reordering(
    tmp_path: Path,
) -> None:
    def component(status: str, attempts: int) -> dict:
        return {
            "kind": "llm",
            "status": status,
            "attempts": attempts,
            "judge": {"model": "openai/gpt-5-mini", "mode": "batched"},
            "criteria": [
                {
                    "id": "same-criterion",
                    "name": "same-criterion",
                    "weight": 1.0,
                    "description": "identical stable metadata",
                    "value": 1.0,
                    "reasoning": "mutable output",
                }
            ],
        }

    trial, transcript = _raw_trial(tmp_path)
    transcript.write_text("agent complete")
    publisher = LiveTrialPublisher()
    job_id = uuid4()
    publisher.publish(trial, job_id=job_id, agent_name="terminus-2")
    verifier = trial / "verifier"
    verifier.mkdir()
    (verifier / "test-stdout.txt").write_text("done\n")
    details = verifier / "reward-details.json"
    details.write_text(
        json.dumps({"quality": [component("errored", 1), component("scored", 1)]})
    )
    publisher.publish(trial, job_id=job_id, agent_name="terminus-2")
    details.write_text(
        json.dumps({"quality": [component("scored", 1), component("errored", 1)]})
    )
    publisher.publish(trial, job_id=job_id, agent_name="terminus-2")
    details.write_text(
        json.dumps({"quality": [component("scored", 1), component("scored", 1)]})
    )
    publisher.publish(trial, job_id=job_id, agent_name="terminus-2")
    publisher.publish(trial, job_id=job_id, agent_name="terminus-2")

    judge_messages = [
        step["message"]
        for step in read_steps(trial)
        if step.get("extra", {}).get("kind") == "judge_attempts"
    ]
    assert judge_messages == [
        "Judge quality[1] errored after 1 attempt (0 retries).",
        "Judge quality[2] scored after 1 attempt (0 retries).",
        "Judge quality[2] scored after 1 attempt (0 retries).",
    ]
    batch = read_latest_step_batch(trial)
    assert batch is not None
    duplicate_keys = [
        key
        for key in batch.evidence_digests
        if key.startswith("verifier/reward-details.json#")
    ]
    assert len(duplicate_keys) == 2

    details.write_text(json.dumps({"quality": [component("scored", 1)]}))
    publisher.publish(trial, job_id=job_id, agent_name="terminus-2")
    shrunk = read_latest_step_batch(trial)
    assert shrunk is not None
    assert (
        len(
            [
                key
                for key in shrunk.evidence_digests
                if key.startswith("verifier/reward-details.json#")
            ]
        )
        == 1
    )

    details.write_text(
        json.dumps({"quality": [component("scored", 1), component("scored", 1)]})
    )
    publisher.publish(trial, job_id=job_id, agent_name="terminus-2")
    assert (
        len(
            [
                step
                for step in read_steps(trial)
                if step.get("extra", {}).get("kind") == "judge_attempts"
            ]
        )
        == 4
    )


def test_raw_transcript_limit_degrades_exactly_like_the_codex_tail_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A raw log over its limit degrades the stream exactly as a Codex log does."""
    trial, transcript = _raw_trial(tmp_path)
    transcript.write_bytes(b"x" * 11)
    monkeypatch.setattr(native_tail_module, "MAX_SOURCE_BYTES", 10)
    publisher = LiveTrialPublisher()

    meta = publisher.publish(
        trial,
        job_id=uuid4(),
        agent_name="terminus-2",
        model_name="claude-sonnet-5",
    )

    assert meta.state is LiveStreamState.DEGRADED
    assert meta.detail == "live view paused; full text when the run ends"
    assert meta.model_name == "claude-sonnet-5"
    assert meta.last_step_id == 0
    assert read_meta(trial) == meta
    assert read_steps(trial) == []
    assert publisher.active_tail_count == 0


def test_codex_keeps_its_structured_projector_beside_a_raw_transcript(
    tmp_path: Path,
) -> None:
    trial, native = _native_trial(tmp_path)
    native.write_text(_message("user", "structured") + "\n")
    (trial / "agent" / "codex.txt").write_text("raw text that must not be published")
    publisher = LiveTrialPublisher()

    meta = publisher.publish(trial, job_id=uuid4(), agent_name="codex")

    assert meta.state is LiveStreamState.RUNNING
    assert read_steps(trial) == [
        {"step_id": 1, "timestamp": "t1", "source": "user", "message": "structured"}
    ]


def _exec_message(text: str, *, item_id: str = "item_0") -> str:
    return json.dumps(
        {
            "type": "item.completed",
            "item": {"id": item_id, "type": "agent_message", "text": text},
        },
        separators=(",", ":"),
    )


def test_codex_without_a_structured_session_streams_exec_steps_from_its_transcript(
    tmp_path: Path,
) -> None:
    """`agent/codex.txt` is exec JSONL: it folds server-side now (414), no
    longer a raw floor the browser had to re-parse."""
    trial, transcript = _raw_trial(tmp_path, agent="codex")
    transcript.write_text("Reading additional input from stdin...\n")
    transcript.write_text(transcript.read_text() + _exec_message("hello") + "\n")

    meta = LiveTrialPublisher().publish(
        trial,
        job_id=uuid4(),
        agent_name="codex",
    )

    assert meta.state is LiveStreamState.RUNNING
    assert meta.live_tier == "incremental"
    published_steps = read_steps(trial)
    assert isinstance(published_steps[0].pop("timestamp"), str)  # arrival time (414)
    assert published_steps == [{"step_id": 1, "source": "agent", "message": "hello"}]
    batch = read_latest_step_batch(trial)
    assert batch is not None
    assert batch.cursor.source == "agent/codex.txt"


def test_empty_codex_transcript_does_not_preempt_a_later_session(
    tmp_path: Path,
) -> None:
    trial, transcript = _raw_trial(tmp_path, agent="codex")
    transcript.write_text("")
    job_id = uuid4()

    waiting = LiveTrialPublisher().publish(
        trial,
        job_id=job_id,
        agent_name="codex",
    )

    assert waiting.last_step_id == 0
    assert read_latest_step_batch(trial) is None

    sessions = trial / "agent" / "sessions" / "2026" / "08" / "27"
    sessions.mkdir(parents=True)
    native = sessions / "rollout.jsonl"
    native.write_text(_message("user", "structured start") + "\n")
    selected = LiveTrialPublisher().publish(
        trial,
        job_id=job_id,
        agent_name="codex",
    )

    assert selected.last_step_id == 1
    assert [step["message"] for step in read_steps(trial)] == ["structured start"]
    batch = read_latest_step_batch(trial)
    assert batch is not None
    assert batch.cursor.source == "agent/sessions/2026/08/27/rollout.jsonl"


def test_codex_transcript_selection_stays_put_when_a_session_appears(
    tmp_path: Path,
) -> None:
    trial, transcript = _raw_trial(tmp_path, agent="codex")
    transcript.write_text(_exec_message("shared output") + "\n")
    publisher = LiveTrialPublisher()
    job_id = uuid4()
    publisher.publish(trial, job_id=job_id, agent_name="codex")

    sessions = trial / "agent" / "sessions" / "2026" / "08" / "27"
    sessions.mkdir(parents=True)
    native = sessions / "rollout.jsonl"
    native.write_text(_message("user", "shared output") + "\n")
    with transcript.open("a") as stream:
        stream.write(_exec_message("continued", item_id="item_1") + "\n")
    stable = LiveTrialPublisher().publish(trial, job_id=job_id, agent_name="codex")

    assert stable.last_step_id == 2
    assert [step["message"] for step in read_steps(trial)] == [
        "shared output",
        "continued",
    ]
    batch = read_latest_step_batch(trial)
    assert batch is not None
    assert batch.cursor.source == "agent/codex.txt"


_CLAUDE_FIXTURE = _GOOSE_FIXTURE.with_name("claude-code-2.1.190-stream.jsonl")


def test_claude_code_streams_folded_steps_from_its_real_stream(tmp_path: Path) -> None:
    trial, transcript = _raw_trial(tmp_path, agent="claude-code")
    transcript.write_text(_CLAUDE_FIXTURE.read_text())
    publisher = LiveTrialPublisher()

    meta = publisher.drain(trial, job_id=uuid4(), agent_name="claude-code")

    assert meta.state is LiveStreamState.RUNNING
    assert meta.live_tier == "incremental"
    assert meta.model_name == "claude-haiku-4-5-20251001"
    steps = read_steps(trial)
    assert [s["source"] for s in steps].count("agent") == 24
    assert [s["source"] for s in steps].count("user") == 1
    assert steps[0]["tool_calls"][0]["function_name"] == "Read"
    batch = read_latest_step_batch(trial)
    assert batch is not None
    assert batch.agent_version == "2.1.190"
    assert batch.cursor.source == "agent/claude-code.txt"


def test_drain_reads_a_final_record_spanning_many_polls(tmp_path: Path) -> None:
    """A final structured record longer than several polls still reaches the stream:
    the drain keeps polling while the tail has not reached the end of its source."""
    trial, transcript = _raw_trial(tmp_path, agent="goose")
    final = "F" * (6 * 256 * 1024)
    event = {
        "type": "message",
        "message": {
            "id": "g1",
            "role": "assistant",
            "created": 1,
            "content": [{"type": "text", "text": final}],
        },
    }
    closing = {
        "type": "message",
        "message": {
            "id": "g2",
            "role": "assistant",
            "created": 2,
            "content": [{"type": "text", "text": "next"}],
        },
    }
    transcript.write_text(json.dumps(event) + "\n" + json.dumps(closing) + "\n")

    LiveTrialPublisher().drain(trial, job_id=uuid4(), agent_name="goose")

    assert final in [step["message"] for step in read_steps(trial)]


def test_meta_reports_the_raw_tier_for_a_text_only_harness(tmp_path: Path) -> None:
    trial, transcript = _raw_trial(tmp_path, agent="terminus-2")
    transcript.write_text("plain text")

    meta = LiveTrialPublisher().publish(trial, job_id=uuid4(), agent_name="terminus-2")

    assert meta.live_tier == "raw"
    assert read_meta(trial) is not None
    assert read_meta(trial).live_tier == "raw"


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
    job_id = uuid4()
    first_reading = threading.Event()
    release_first = threading.Event()
    contention_observed = threading.Event()
    contender_state = threading.local()
    real_flock = fcntl.flock

    class PausedTailer(CodexNativeTailer):
        def tail(self, trial: Path, *, last_step_id: int):
            first_reading.set()
            assert release_first.wait(timeout=3), "first publisher was not released"
            return super().tail(trial, last_step_id=last_step_id)

    def observe_contention(fd: int, operation: int) -> None:
        if getattr(contender_state, "first_lock", False):
            contender_state.first_lock = False
            # Probe the real kernel lock while the first publisher holds its cursor.
            with pytest.raises(BlockingIOError):
                real_flock(fd, operation | fcntl.LOCK_NB)
            contention_observed.set()
        real_flock(fd, operation)

    monkeypatch.setattr(fcntl, "flock", observe_contention)

    def publish_second():
        contender_state.first_lock = True
        return LiveTrialPublisher().publish(trial, job_id=job_id, agent_name="codex")

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(
            LiveTrialPublisher(tailer=PausedTailer()).publish,
            trial,
            job_id=job_id,
            agent_name="codex",
        )
        try:
            assert first_reading.wait(timeout=3), (
                "first publisher did not reach its tail"
            )
            second = pool.submit(publish_second)
            assert contention_observed.wait(timeout=3), "publishers did not contend"
            assert not second.done()
        finally:
            release_first.set()
        outcomes = [future.result(timeout=3) for future in (first, second)]

    assert all(outcome.last_step_id == 1 for outcome in outcomes)
    assert [step["message"] for step in read_steps(trial)] == ["publish once"]


def _with_task(trial: Path, instruction: str) -> Path:
    """The task directory the watcher hands down from the trial's `config.json`."""
    task = trial.parent / "task-bundle"
    task.mkdir(exist_ok=True)
    (task / "instruction.md").write_text(instruction)
    return task


def test_a_stream_opens_on_the_task_instruction_for_a_harness_that_never_echoes_it(
    tmp_path: Path,
) -> None:
    """446: claude-code's log starts on the agent; the preview had no request."""
    trial, transcript = _raw_trial(tmp_path, agent="claude-code")
    task = _with_task(trial, "Fix the failing parser test.\n")
    transcript.write_text(_CLAUDE_FIXTURE.read_text())

    LiveTrialPublisher().drain(
        trial, job_id=uuid4(), agent_name="claude-code", task_dir=task
    )

    steps = read_steps(trial)
    assert (steps[0]["step_id"], steps[0]["source"]) == (1, "user")
    assert steps[0]["message"] == "Fix the failing parser test.\n"
    assert steps[1]["tool_calls"][0]["function_name"] == "Read"
    assert [s["step_id"] for s in steps] == list(range(1, len(steps) + 1))
    assert [s["source"] for s in steps].count("agent") == 24


def test_an_instruction_too_big_for_the_stream_pauses_without_being_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An opening request that could never fit the stream file pauses the view
    before it is read, as appending it would; nothing is cut."""
    trial, transcript = _raw_trial(tmp_path, agent="claude-code")
    task = _with_task(trial, "x" * 4096)
    transcript.write_text(_CLAUDE_FIXTURE.read_text())
    monkeypatch.setattr(publisher_module, "MAX_LIVE_STREAM_BYTES", 1024, raising=False)
    read_sizes: list[int] = []
    real_read = os.read

    def counting_read(descriptor: int, size: int) -> bytes:
        """Record what the publisher reads, then read."""
        chunk = real_read(descriptor, size)
        read_sizes.append(len(chunk))
        return chunk

    monkeypatch.setattr(publisher_module.os, "read", counting_read)

    meta = LiveTrialPublisher().drain(
        trial, job_id=uuid4(), agent_name="claude-code", task_dir=task
    )

    assert meta.state is LiveStreamState.DEGRADED
    assert meta.detail == "live view paused; full text when the run ends"
    assert 4096 not in read_sizes


def test_an_instruction_whose_json_outgrows_the_stream_pauses_while_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Characters JSON escapes count at their encoded size: 300 NULs are 1,800
    bytes in the stream, so the read pauses before the text is held or decoded."""
    trial, transcript = _raw_trial(tmp_path, agent="claude-code")
    task = _with_task(trial, "\x00" * 300)
    transcript.write_text(_CLAUDE_FIXTURE.read_text())
    monkeypatch.setattr(publisher_module, "MAX_LIVE_STREAM_BYTES", 1024, raising=False)
    with pytest.raises(TailLimitError):
        publisher_module._read_unfollowed(task / "instruction.md")
    assert (
        publisher_module._json_string_bytes(b'a"\\\n\x00\x1f\xc3\xa9')
        == len(json.dumps('a"\\\n\x00\x1fé', ensure_ascii=False).encode()) - 2
    )


def test_a_multi_step_task_opens_on_its_first_step_instruction(
    tmp_path: Path,
) -> None:
    trial, transcript = _raw_trial(tmp_path, agent="claude-code")
    task = _with_task(trial, "unused")
    (task / "instruction.md").unlink()
    (task / "task.toml").write_text('[[steps]]\nname = "a"\n\n[[steps]]\nname = "b"\n')
    for name, text in (("b", "second step"), ("a", "first step")):
        (task / "steps" / name).mkdir(parents=True)
        (task / "steps" / name / "instruction.md").write_text(text)
    transcript.write_text(_CLAUDE_FIXTURE.read_text())

    LiveTrialPublisher().drain(
        trial, job_id=uuid4(), agent_name="claude-code", task_dir=task
    )

    first = read_steps(trial)[0]
    assert first["source"] == "user"
    assert first["message"].startswith("first step")
    assert "multi-step task" in first["message"]
    assert "second step" not in first["message"]


def test_the_task_instruction_is_published_once_across_polls_and_a_restart(
    tmp_path: Path,
) -> None:
    """446: the shifted ids must survive the tail's own resume, poll after poll."""
    lines = _CLAUDE_FIXTURE.read_text().splitlines(keepends=True)
    whole, transcript = _raw_trial(tmp_path / "whole", agent="claude-code")
    task = _with_task(whole, "Fix the failing parser test.\n")
    transcript.write_text("".join(lines))
    job_id = uuid4()
    drain = {"job_id": job_id, "agent_name": "claude-code", "task_dir": task}
    LiveTrialPublisher().drain(whole, **drain)

    polled, transcript = _raw_trial(tmp_path / "polled", agent="claude-code")
    publisher = LiveTrialPublisher()
    for cut in (len(lines) // 3, 2 * len(lines) // 3):
        transcript.write_text("".join(lines[:cut]))
        publisher.drain(polled, **drain)
    transcript.write_text("".join(lines))
    LiveTrialPublisher().drain(polled, **drain)

    def shape(trial: Path) -> list[tuple[int, str, str]]:
        return [(s["step_id"], s["source"], s["message"]) for s in read_steps(trial)]

    assert shape(polled) == shape(whole)
    assert [source for _, source, _ in shape(polled)].count("user") == 2


def test_a_harness_that_echoes_its_prompt_is_not_given_a_second_one(
    tmp_path: Path,
) -> None:
    """446: codex writes its own user step before the agent's first step."""
    trial, native = _native_trial(tmp_path)
    task = _with_task(trial, "Fix the failing parser test.\n")
    native.write_text(
        _event("session_meta", {"cli_version": "1.2.3", "originator": "codex"})
        + "\n"
        + _message("user", "Fix the failing parser test.\n")
        + "\n"
        + _message("assistant", "Reading the parser.")
        + "\n"
    )

    LiveTrialPublisher().drain(trial, job_id=uuid4(), agent_name="codex", task_dir=task)

    steps = read_steps(trial)
    assert [s["source"] for s in steps].count("user") == 1
    assert [s["step_id"] for s in steps] == list(range(1, len(steps) + 1))


def test_an_instruction_the_publisher_must_not_follow_is_left_out(
    tmp_path: Path,
) -> None:
    """446: the instruction is never read through a link, like every live source."""
    trial, transcript = _raw_trial(tmp_path, agent="claude-code")
    task = _with_task(trial, "unused")
    secret = tmp_path / "host-secret"
    secret.write_text("not for the preview")
    (task / "instruction.md").unlink()
    (task / "instruction.md").symlink_to(secret)
    transcript.write_text(_CLAUDE_FIXTURE.read_text())

    LiveTrialPublisher().drain(
        trial, job_id=uuid4(), agent_name="claude-code", task_dir=task
    )

    steps = read_steps(trial)
    assert steps[0]["source"] == "agent"
    assert all("not for the preview" not in s["message"] for s in steps)


def test_a_huge_instruction_opens_the_stream_whole(tmp_path: Path) -> None:
    """446: the opening request is read whole, never cut, whatever its size."""
    trial, transcript = _raw_trial(tmp_path, agent="claude-code")
    instruction = "Fix the failing parser test. " * 40_000
    task = _with_task(trial, instruction)
    transcript.write_text(_CLAUDE_FIXTURE.read_text())

    LiveTrialPublisher().drain(
        trial, job_id=uuid4(), agent_name="claude-code", task_dir=task
    )

    first = read_steps(trial)[0]
    assert first["source"] == "user"
    assert first["message"] == instruction


def test_a_full_live_stream_file_pauses_the_view_instead_of_failing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D1: the one remaining bound ends in the paused notice, never a cut message."""
    trial, native = _native_trial(tmp_path)
    native.write_text(_message("user", "first") + "\n")
    publisher = LiveTrialPublisher()
    job_id = uuid4()
    assert publisher.publish(trial, job_id=job_id, agent_name="codex").state is (
        LiveStreamState.RUNNING
    )
    written = (trial / ".ge-live" / "steps.jsonl").stat().st_size
    monkeypatch.setattr(live_trajectory_module, "_MAX_TRAJECTORY_BYTES", written + 100)

    with native.open("a") as stream:
        stream.write(_message("user", "y" * 500, timestamp="t2") + "\n")
    paused = publisher.publish(trial, job_id=job_id, agent_name="codex")

    assert paused.state is LiveStreamState.DEGRADED
    assert paused.detail == "live view paused; full text when the run ends"
    assert [s["message"] for s in read_steps(trial)] == ["first"]


def test_a_full_live_stream_stays_paused_without_retailing_each_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A full stream file can never take the waiting message, so later ticks keep the
    paused notice instead of re-reading and re-projecting it."""
    trial, native = _native_trial(tmp_path)
    native.write_text(_message("user", "first") + "\n")
    publisher = LiveTrialPublisher()
    job_id = uuid4()
    publisher.publish(trial, job_id=job_id, agent_name="codex")
    written = (trial / ".ge-live" / "steps.jsonl").stat().st_size
    monkeypatch.setattr(live_trajectory_module, "_MAX_TRAJECTORY_BYTES", written + 100)
    with native.open("a") as stream:
        stream.write(_message("user", "y" * 500, timestamp="t2") + "\n")
    publisher.publish(trial, job_id=job_id, agent_name="codex")
    tails: list[Path] = []
    real_tail = publisher._tail

    def counting_tail(trial: Path, **kwargs: Any) -> Any:
        """Record each tail, then tail."""
        tails.append(trial)
        return real_tail(trial, **kwargs)

    monkeypatch.setattr(publisher, "_tail", counting_tail)
    again = publisher.publish(trial, job_id=job_id, agent_name="codex")

    assert again.detail == "live view paused; full text when the run ends"
    assert tails == []


def test_a_full_stream_latch_is_released_when_the_trial_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Releasing the trial or publishing its terminal state drops the latch."""
    trial, native = _native_trial(tmp_path)
    native.write_text(_message("user", "first") + "\n")
    publisher = LiveTrialPublisher()
    job_id = uuid4()
    publisher.publish(trial, job_id=job_id, agent_name="codex")
    written = (trial / ".ge-live" / "steps.jsonl").stat().st_size
    monkeypatch.setattr(live_trajectory_module, "_MAX_TRAJECTORY_BYTES", written + 100)
    with native.open("a") as stream:
        stream.write(_message("user", "y" * 500, timestamp="t2") + "\n")

    publisher.publish(trial, job_id=job_id, agent_name="codex")
    assert trial in publisher._full_trials
    publisher.release(trial)
    assert trial not in publisher._full_trials

    publisher.publish(trial, job_id=job_id, agent_name="codex")
    assert trial in publisher._full_trials
    with suppress(Exception):
        publisher.publish_terminal(
            trial, job_id=job_id, state=LiveStreamState.COMPLETE, trial_id=None
        )
    assert trial not in publisher._full_trials


def test_a_three_mib_step_is_appended_and_read_back_whole(tmp_path: Path) -> None:
    """S5: no step is dropped for its size; it is appended and returned whole."""
    trial, native = _native_trial(tmp_path)
    big = "z" * (3 * 1024 * 1024)
    native.write_text(_message("user", big) + "\n")

    publisher = LiveTrialPublisher()
    job_id = uuid4()
    for _ in range(6):  # one 1 MiB read per poll carries the line across polls
        publisher.publish(trial, job_id=job_id, agent_name="codex")

    assert [s["message"] for s in read_steps(trial)] == [big]


def test_verifier_details_written_by_a_non_root_verifier_user_are_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A task's `[verifier] user` owns reward-details.json until Harbor's end-of-run
    chown; the read rests on traversal, type, link and mode checks, not on owner."""
    from test_live_native_tail import _ForeignOwnerOs

    verifier = tmp_path / "task__trial" / "verifier"
    verifier.mkdir(parents=True)
    (verifier / "reward-details.json").write_text('{"recall": {"criteria": []}}')
    monkeypatch.setattr(publisher_module, "os", _ForeignOwnerOs())

    read = publisher_module._read_verifier_details(tmp_path / "task__trial")

    assert read is not None
    assert read[1] == {"recall": {"criteria": []}}


def _codex_token_count(total: int, *, timestamp: str = "t2") -> str:
    """One Codex token_count event closing the preceding assistant turn."""
    return _event(
        "event_msg",
        {
            "type": "token_count",
            "info": {
                "total_token_usage": {
                    "input_tokens": total,
                    "output_tokens": 0,
                    "total_tokens": total,
                }
            },
        },
        timestamp=timestamp,
    )


@pytest.mark.parametrize(
    "mode", ["final_same", "final_restarted", "live_same", "live_restarted"]
)
def test_single_step_codex_pending_final_and_verifier_transition(
    tmp_path: Path, mode: str
) -> None:
    """Single-step Codex flushes a pending final turn and hands off to verifier."""
    trial, native = _native_trial(tmp_path)
    native.write_text(
        "\n".join(
            [
                _event("turn_context", {"model": "gpt-5-mini"}, timestamp="t1"),
                _message("user", "Single step prompt.\n", timestamp="t1"),
                _message("assistant", "single complete", timestamp="t2"),
                _codex_token_count(50, timestamp="t2"),
                _message("assistant", "single pending final", timestamp="t3"),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    job_id = uuid4()
    publisher = LiveTrialPublisher()
    publisher.drain(trial, job_id=job_id, agent_name="codex")
    assert [(s["source"], s["message"]) for s in read_steps(trial)] == [
        ("user", "Single step prompt.\n"),
        ("agent", "single complete"),
    ]

    verifier = trial / "verifier"
    verifier.mkdir()
    (verifier / "test-stdout.txt").write_text("single ver ok\n", encoding="utf-8")
    (verifier / "reward-details.json").write_text(
        json.dumps(
            {
                "quality": {
                    "kind": "llm",
                    "status": "scored",
                    "attempts": 1,
                }
            }
        ),
        encoding="utf-8",
    )

    next_publisher = LiveTrialPublisher() if mode.endswith("restarted") else publisher
    meta = next_publisher.drain(
        trial,
        job_id=job_id,
        agent_name="codex",
        final=mode.startswith("final_"),
    )
    assert meta.state is LiveStreamState.RUNNING
    assert [(s["source"], s["message"]) for s in read_steps(trial)] == [
        ("user", "Single step prompt.\n"),
        ("agent", "single complete"),
        ("agent", "single pending final"),
        ("system", "Verifier started."),
        ("system", "single ver ok\n"),
        ("system", "Judge quality scored after 1 attempt (0 retries)."),
    ]
    batch = read_latest_step_batch(trial)
    assert batch is not None
    assert batch.cursor.source == "verifier/test-stdout.txt"

    _authoritative_trajectory(trial, {"steps": [{"message": "authoritative"}]})
    trial_id = uuid4()
    sealed = next_publisher.publish_terminal(
        trial,
        job_id=job_id,
        state=LiveStreamState.COMPLETE,
        trial_id=trial_id,
    )
    assert sealed.state is LiveStreamState.COMPLETE
    assert sealed.last_step_id == 6
    after = next_publisher.publish(trial, job_id=job_id, agent_name="codex", final=True)
    assert after.state is LiveStreamState.COMPLETE
    assert len(read_steps(trial)) == 6


def test_single_step_codex_pending_turn_waits_without_verifier_or_spin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pending Codex turns wait until final without looping when no verifier exists."""
    trial, native = _native_trial(tmp_path)
    native.write_text(
        "\n".join(
            [
                _message("user", "Prompt.\n", timestamp="t1"),
                _message("assistant", "done turn", timestamp="t2"),
                _codex_token_count(20, timestamp="t2"),
                _message("assistant", "still pending", timestamp="t3"),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    job_id = uuid4()
    publisher = LiveTrialPublisher()
    real_publish = publisher.publish
    calls = 0

    def counted_publish(*args: Any, **kwargs: Any) -> LiveStreamMeta:
        """Count publish calls inside drain to detect any progress loop."""
        nonlocal calls
        calls += 1
        return real_publish(*args, **kwargs)

    monkeypatch.setattr(publisher, "publish", counted_publish)

    publisher.drain(trial, job_id=job_id, agent_name="codex")
    assert calls == 2
    assert [s["message"] for s in read_steps(trial)] == ["Prompt.\n", "done turn"]

    calls = 0
    publisher.drain(trial, job_id=job_id, agent_name="codex")
    assert calls == 1
    assert [s["message"] for s in read_steps(trial)] == ["Prompt.\n", "done turn"]

    calls = 0
    publisher.drain(trial, job_id=job_id, agent_name="codex", final=True)
    assert calls <= 3
    assert [s["message"] for s in read_steps(trial)] == [
        "Prompt.\n",
        "done turn",
        "still pending",
    ]
    batch = read_latest_step_batch(trial)
    assert batch is not None
    assert batch.cursor.offset == native.stat().st_size

    calls = 0
    publisher.drain(trial, job_id=job_id, agent_name="codex", final=True)
    assert calls == 1
    assert len(read_steps(trial)) == 3


def test_single_step_codex_unterminated_final_record_waits_then_flushes_at_final(
    tmp_path: Path,
) -> None:
    """An unterminated final Codex JSON line waits when live and flushes on final."""
    trial, native = _native_trial(tmp_path)
    native.write_text(
        _message("user", "Prompt.\n", timestamp="t1")
        + "\n"
        + _message("assistant", "unterminated final", timestamp="t2"),
        encoding="utf-8",
    )
    job_id = uuid4()
    publisher = LiveTrialPublisher()
    publisher.drain(trial, job_id=job_id, agent_name="codex")
    assert [s["message"] for s in read_steps(trial)] == ["Prompt.\n"]

    LiveTrialPublisher().drain(trial, job_id=job_id, agent_name="codex", final=True)
    assert [s["message"] for s in read_steps(trial)] == [
        "Prompt.\n",
        "unterminated final",
    ]
    batch = read_latest_step_batch(trial)
    assert batch is not None
    assert batch.cursor.offset == native.stat().st_size
