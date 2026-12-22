from __future__ import annotations

import hashlib
import json
import os
from collections import Counter
from pathlib import Path
from unittest.mock import ANY
from uuid import UUID

import pytest
from harbor.models.trial.paths import TrialPaths
from live_stop_support import FIXTURES, STOPS, stopped_log, stored_fold, unstamped

import ge_core.live.native_tail as native_tail_module
import ge_core.live.watcher as watcher_module
from ge_cli_core.scrubber import Scrubber
from ge_core.live.native_tail import CodexNativeTailer
from ge_core.live.publisher import LiveTrialPublisher
from ge_core.live.watcher import TrialWatcher
from ge_core.live_trajectory import (
    LiveStreamState,
    read_authoritative,
    read_meta,
    read_steps,
)

JOB_ID = UUID("11111111-2222-4333-8444-555555555555")
FIXTURE = Path(__file__).parent / "data" / "codex_live"

pytestmark = pytest.mark.usefixtures("private_umask")


def _claimed(step: dict) -> dict:
    return {key: step.get(key) for key in ("step_id", "timestamp", "source", "message")}


def test_projection_matches_stored_atif() -> None:
    from ge_cli_core.codex_projection import CodexProjector, ProjectionState

    lines = (FIXTURE / "native.jsonl").read_text().splitlines()
    records = [json.loads(line) for line in lines]
    stored = json.loads((FIXTURE / "trajectory.json").read_text())

    projected = CodexProjector().project(lines)

    assert len(records) == 269
    assert Counter(record["type"] for record in records) == {
        "session_meta": 1,
        "event_msg": 106,
        "response_item": 160,
        "world_state": 1,
        "turn_context": 1,
    }
    kind_sequence = "\n".join(record["type"] for record in records)
    assert hashlib.sha256(kind_sequence.encode()).hexdigest() == (
        "26639d1f581390a3de33e39999855b9ae2f5e0f0b44d11fafceabd4c5a9aa92e"
    )
    assert projected.state is ProjectionState.SUPPORTED
    assert projected.agent == stored["agent"]
    assert projected.agent["model_name"] == "gpt-5.4-mini"
    assert len(projected.steps) == len(stored["steps"]) == 39
    assert Counter(step["source"] for step in stored["steps"]) == {
        "system": 1,
        "user": 2,
        "agent": 36,
    }
    assert [_claimed(step) for step in projected.steps] == [
        _claimed(step) for step in stored["steps"]
    ]
    assert projected.total_tokens == 2_664_754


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


def _trial(
    output: Path,
    name: str,
    *,
    agent: str = "codex",
    model: str | None = "gpt-5-mini",
    message: str | None = None,
    transcript: str | None = None,
) -> Path:
    trial = output / name
    trial.mkdir(parents=True)
    (trial / "config.json").write_text(
        json.dumps({"agent": {"name": agent, "model_name": model}})
    )
    if message is not None:
        sessions = trial / "agent" / "sessions" / "2026" / "08" / "19"
        sessions.mkdir(parents=True)
        (sessions / "rollout.jsonl").write_text(_message("user", message) + "\n")
    if transcript is not None:
        agent_dir = trial / "agent"
        agent_dir.mkdir(parents=True, exist_ok=True)
        (agent_dir / f"{agent}.txt").write_text(transcript)
    return trial


def test_watch_job_discovers_trials_in_stable_order_and_publishes_states(
    tmp_path: Path,
) -> None:
    output = tmp_path / "job"
    codex = _trial(output, "b-codex", message="live")
    raw = _trial(
        output,
        "a-claude",
        agent="terminus-2",
        model="claude-sonnet-5",
        transcript="raw preview",
    )

    watched = TrialWatcher().watch_job(output, job_id=JOB_ID)

    assert [meta.trial_name for meta in watched] == ["a-claude", "b-codex"]
    assert [meta.state for meta in watched] == [
        LiveStreamState.RUNNING,
        LiveStreamState.RUNNING,
    ]
    assert read_meta(raw) == watched[0]
    assert read_meta(codex) == watched[1]
    assert read_steps(raw) == [
        {"step_id": 1, "timestamp": ANY, "source": "agent", "message": "raw preview"}
    ]
    assert read_steps(codex) == [
        {"step_id": 1, "timestamp": "t1", "source": "user", "message": "live"}
    ]


def test_watch_job_accepts_pinned_harbor_mounted_directory_modes(
    tmp_path: Path,
) -> None:
    output = tmp_path / "job"
    paths = TrialPaths(output / "harbor-mounted")
    paths.mkdir()
    paths.config_path.write_text(
        json.dumps({"agent": {"name": "codex", "model_name": "gpt-5-mini"}})
    )
    sessions = paths.agent_dir / "sessions" / "2026" / "08" / "20"
    sessions.mkdir(parents=True)
    (sessions / "rollout.jsonl").write_text(_message("user", "from Harbor") + "\n")
    paths.chmod_dir()

    assert paths.trial_dir.stat().st_mode & 0o777 == 0o777
    assert paths.agent_dir.stat().st_mode & 0o777 == 0o777

    watched = TrialWatcher().watch_job(output, job_id=JOB_ID)

    assert len(watched) == 1
    assert watched[0].state is LiveStreamState.RUNNING
    assert [step["message"] for step in read_steps(paths.trial_dir)] == ["from Harbor"]


def test_reconcile_job_publishes_scrubbed_authoritative_terminal_state(
    tmp_path: Path,
) -> None:
    output = tmp_path / "job"
    trial = _trial(output, "codex-trial", message="preview")
    watcher = TrialWatcher()
    watcher.watch_job(output, job_id=JOB_ID)
    secret = "sk-test-terminal-watcher-secret-123456789"
    (trial / "agent" / "trajectory.json").write_text(
        json.dumps(
            {
                "steps": [{"message": f"authoritative {secret}"}],
                "final_metrics": {"total_cost_usd": 0.5},
            }
        )
    )
    trial_id = UUID("aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")

    reconciled = watcher.reconcile_job(
        output,
        job_id=JOB_ID,
        trial_ids={trial.name: trial_id},
        state=LiveStreamState.COMPLETE,
        scrub=Scrubber([secret]),
    )

    assert len(reconciled) == 1
    meta = reconciled[0]
    assert meta.state is LiveStreamState.COMPLETE
    assert meta.trial_id == trial_id
    assert meta.estimated_cost_usd == 0.5
    assert read_meta(trial) == meta.model_copy(
        update={"authoritative_trajectory": None}
    )
    assert read_authoritative(trial, stream_ref=meta.stream_ref) == {
        "steps": [{"message": "authoritative [redacted:openai-api-key]"}],
        "final_metrics": {"total_cost_usd": 0.5},
    }
    assert watcher.active_tail_count == 0


def test_missing_terminal_output_logs_no_secondary_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    warnings: list[tuple[str, dict[str, object]]] = []

    def record_warning(message: str, *args: object, **kwargs: object) -> None:
        warnings.append((message % args, kwargs))

    monkeypatch.setattr(watcher_module.logger, "warning", record_warning)
    reconciled = TrialWatcher().reconcile_job(
        tmp_path / "missing",
        job_id=JOB_ID,
        trial_ids={},
        state=LiveStreamState.FAILED,
    )

    assert reconciled == []
    assert warnings == [
        (
            f"terminal live trial output unavailable for job {JOB_ID}",
            {},
        )
    ]


def test_reconcile_job_drains_final_verifier_evidence_before_sealing(
    tmp_path: Path,
) -> None:
    output = tmp_path / "job"
    trial = _trial(
        output,
        "claude-trial",
        agent="terminus-2",
        transcript="agent output",
    )
    watcher = TrialWatcher()
    watcher.watch_job(output, job_id=JOB_ID)
    with (trial / "agent" / "terminus-2.txt").open("a") as stream:
        stream.write(" done")
    verifier = trial / "verifier"
    verifier.mkdir()
    (verifier / "test-stdout.txt").write_text("verifier output\n")
    (verifier / "reward-details.json").write_text(
        json.dumps({"quality": {"kind": "agent", "status": "scored", "attempts": 2}})
    )
    (trial / "agent" / "trajectory.json").write_text(
        json.dumps({"schema_version": "ATIF-v1.7", "steps": []})
    )

    reconciled = watcher.reconcile_job(
        output,
        job_id=JOB_ID,
        trial_ids={},
        state=LiveStreamState.COMPLETE,
    )

    assert len(reconciled) == 1
    assert reconciled[0].last_step_id == 5
    assert [step["message"] for step in read_steps(trial)] == [
        "agent output",
        " done",
        "Verifier started.",
        "verifier output\n",
        "Judge quality scored after 2 attempts (1 retry).",
    ]


def test_a_cancelled_cline_probe_matches_the_stored_fold_across_blank_lines(
    tmp_path: Path,
) -> None:
    """The warning paragraphs on either side of a blank line are separate live steps,
    as they are in the stored fold over the same 254 lines."""
    lines = (FIXTURES / "cline-cli-stream.jsonl").read_text().splitlines()[:254]
    body = ("\n".join(lines) + "\n").encode()
    output = tmp_path / "job"
    trial = _trial(output, "cline-probe", agent="cline-cli", model=None)
    (trial / "agent").mkdir()
    (trial / "agent" / "cline.txt").write_bytes(body)
    watcher = TrialWatcher()
    watcher.watch_job(output, job_id=JOB_ID, drain=True)

    watcher.reconcile_job(
        output, job_id=JOB_ID, trial_ids={}, state=LiveStreamState.CANCELLED
    )

    fold = stored_fold("cline-cli", body)
    assert [unstamped(s) for s in read_steps(trial)] == [
        unstamped(s) for s in fold.steps
    ]
    assert len(fold.steps) == 10


@pytest.mark.parametrize("first_poll", [False, True])
@pytest.mark.parametrize("stop", STOPS)
def test_a_cancelled_trial_seals_the_steps_and_total_the_stored_fold_has(
    tmp_path: Path, stop: str, first_poll: bool
) -> None:
    """A run cancelled before its turn ended, with no verifier output, seals the steps
    and total the stored fold of the same bytes has, polled live before or not."""
    agent, log_name, body = stopped_log(stop)
    output = tmp_path / "job"
    trial = _trial(output, "stopped-trial", agent=agent, model=None)
    (trial / "agent").mkdir()
    (trial / "agent" / log_name).write_bytes(body)
    watcher = TrialWatcher()
    if not first_poll:
        watcher.watch_job(output, job_id=JOB_ID, drain=True)

    (meta,) = watcher.reconcile_job(
        output, job_id=JOB_ID, trial_ids={}, state=LiveStreamState.CANCELLED
    )

    fold = stored_fold(agent, body)
    assert fold.steps
    assert [unstamped(s) for s in read_steps(trial)] == [
        unstamped(s) for s in fold.steps
    ]
    assert meta.state is LiveStreamState.CANCELLED
    assert meta.total_tokens == fold.total_tokens


def _poll_cline(output: Path, *writes: bytes) -> tuple[list[dict], LiveStreamState]:
    """Write each chunk to a Cline log in turn, polling live after each; return the
    published steps and the stream state after the last poll."""
    trial = _trial(output, "cline-trial", agent="cline-cli", model=None)
    (trial / "agent").mkdir()
    watcher = TrialWatcher()
    for chunk in writes:
        with (trial / "agent" / "cline.txt").open("ab") as log:
            log.write(chunk)
        watcher.watch_job(output, job_id=JOB_ID, drain=True)
    meta = read_meta(trial)
    assert meta is not None
    return [unstamped(s) for s in read_steps(trial)], meta.state


_CLINE_HEAD = (
    b"\n".join((FIXTURES / "cline-cli-stream.jsonl").read_bytes().splitlines()[:100])
    + b"\n"
)


@pytest.mark.parametrize("character", ["\u2014", "\U0001f600"])
def test_a_poll_ending_inside_a_character_of_a_prose_line_holds_that_line(
    tmp_path: Path, character: str
) -> None:
    """A prose line the agent stopped writing inside a character waits for the rest:
    the poll publishes what it would without that line, and the stream stays running."""
    before, state = _poll_cline(tmp_path / "before", _CLINE_HEAD)
    assert before and state is LiveStreamState.RUNNING
    encoded = character.encode()
    cut = _CLINE_HEAD + b"Warning " + encoded[:-1]

    assert _poll_cline(tmp_path / "cut", cut) == (before, LiveStreamState.RUNNING)

    finished = _poll_cline(tmp_path / "finished", cut, encoded[-1:] + b" done\n")
    whole = _poll_cline(tmp_path / "whole", cut + encoded[-1:] + b" done\n")
    assert finished == whole and len(whole[0]) > len(before)


def test_a_poll_ending_on_a_whole_character_of_a_prose_line_shows_it(
    tmp_path: Path,
) -> None:
    """A prose line that ends on a whole character is shown at once, as before, even
    when its last 4 bytes start inside an earlier character."""
    steps, state = _poll_cline(
        tmp_path / "whole", _CLINE_HEAD + "Warning \u2014ok".encode()
    )
    assert state is LiveStreamState.RUNNING
    assert "Warning \u2014ok" in steps[-1]["message"]


@pytest.mark.parametrize("line", [b"Warning \xff", b"Warning \xff more \xe2\x80"])
def test_a_prose_line_with_an_invalid_byte_still_degrades_the_poll(
    tmp_path: Path, line: bytes
) -> None:
    """A byte that can never be UTF-8 fails the strict decode even before an unfinished
    character, so the poll marks the stream DEGRADED and publishes nothing."""
    steps, state = _poll_cline(tmp_path / "bad", _CLINE_HEAD + line)
    assert (steps, state) == ([], LiveStreamState.DEGRADED)


def test_reconcile_job_drains_more_than_two_verifier_stdout_chunks(
    tmp_path: Path,
) -> None:
    output = tmp_path / "job"
    trial = _trial(
        output,
        "claude-large-verifier",
        agent="terminus-2",
        transcript="agent output",
    )
    watcher = TrialWatcher()
    watcher.watch_job(output, job_id=JOB_ID)
    verifier = trial / "verifier"
    verifier.mkdir()
    chunk = native_tail_module.MAX_RAW_BYTES_PER_POLL
    stdout_payload = "a" * chunk + "b" * chunk + "final verifier bytes"
    (verifier / "test-stdout.txt").write_text(stdout_payload)
    (trial / "agent" / "trajectory.json").write_text(
        json.dumps({"schema_version": "ATIF-v1.7", "steps": []})
    )

    reconciled = watcher.reconcile_job(
        output,
        job_id=JOB_ID,
        trial_ids={},
        state=LiveStreamState.COMPLETE,
    )

    assert len(reconciled) == 1
    verifier_steps = [
        step
        for step in read_steps(trial)
        if step.get("extra", {}).get("channel") == "stdout"
    ]
    assert "".join(step["message"] for step in verifier_steps) == stdout_payload


def test_terminal_preparer_observes_fully_drained_steps(tmp_path: Path) -> None:
    output = tmp_path / "job"
    trial = _trial(
        output,
        "image-build",
        agent="image-build",
        model=None,
        transcript="first chunk",
    )
    watcher = TrialWatcher()
    watcher.watch_job(output, job_id=JOB_ID)
    with (trial / "agent" / "image-build.txt").open("a") as stream:
        stream.write(" final chunk")
    prepared: list[str] = []

    def prepare(candidate: Path) -> None:
        steps = read_steps(candidate)
        prepared.extend(step["message"] for step in steps)
        (candidate / "agent" / "trajectory.json").write_text(
            json.dumps({"schema_version": "ATIF-v1.7", "steps": steps})
        )

    reconciled = watcher.reconcile_job(
        output,
        job_id=JOB_ID,
        trial_ids={},
        state=LiveStreamState.COMPLETE,
        prepare_terminal=prepare,
    )

    assert prepared == ["first chunk", " final chunk"]
    assert reconciled[0].authoritative_trajectory == {
        "schema_version": "ATIF-v1.7",
        "steps": read_steps(trial),
    }


def test_reconcile_job_isolates_one_terminal_publication_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / "job"
    failed = _trial(output, "a-failed", message="one")
    healthy = _trial(output, "b-healthy", message="two")
    watcher = TrialWatcher()
    watcher.watch_job(output, job_id=JOB_ID)
    original = watcher._publisher.publish_terminal

    def fail_first(trial: Path, **kwargs):
        if trial == failed:
            raise OSError("private detail must not escape")
        return original(trial, **kwargs)

    monkeypatch.setattr(watcher._publisher, "publish_terminal", fail_first)

    reconciled = watcher.reconcile_job(
        output,
        job_id=JOB_ID,
        trial_ids={},
        state=LiveStreamState.FAILED,
    )

    assert [meta.trial_name for meta in reconciled] == [healthy.name]
    assert read_meta(failed).state is LiveStreamState.RUNNING
    assert read_meta(healthy).state is LiveStreamState.FAILED


def test_invalid_config_is_categorical_and_does_not_echo_content(
    tmp_path: Path,
) -> None:
    output = tmp_path / "job"
    trial = output / "bad-config"
    trial.mkdir(parents=True)
    secret = "sk-test-invalid-config-secret-123456789"
    (trial / "config.json").write_text("{" + secret)

    watched = TrialWatcher().watch_job(output, job_id=JOB_ID)

    assert len(watched) == 1
    assert watched[0].state is LiveStreamState.DEGRADED
    assert watched[0].agent_name == "unknown"
    assert watched[0].detail == "trial configuration is unavailable"
    assert secret not in watched[0].model_dump_json()


def test_invalid_config_cannot_rebind_another_jobs_durable_steps(
    tmp_path: Path,
) -> None:
    output = tmp_path / "job"
    trial = _trial(output, "bound-trial", message="belongs to A")
    watcher = TrialWatcher()
    job_a = JOB_ID
    job_b = UUID("aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")
    first = watcher.watch_job(output, job_id=job_a)
    assert len(first) == 1

    (trial / "config.json").write_text("not-json")
    rebound = watcher.watch_job(output, job_id=job_b)

    assert rebound == []
    meta = read_meta(trial)
    assert meta is not None and meta.stream_ref == f"{job_a}:bound-trial"
    assert [step["message"] for step in read_steps(trial)] == ["belongs to A"]
    assert watcher.active_tail_count == 0


def test_unpublishable_trials_release_capacity_and_preserve_durable_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(native_tail_module, "MAX_ACTIVE_TAILS", 1)
    first_output = tmp_path / "first-job"
    first_trial = _trial(first_output, "first", message="publish once")
    native = next((first_trial / "agent" / "sessions").rglob("*.jsonl"))
    with native.open("a") as stream:
        stream.write(
            _event(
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
    watcher = TrialWatcher(publisher=publisher)
    initial = watcher.watch_job(first_output, job_id=JOB_ID)[0]
    assert watcher.active_tail_count == 1

    (first_trial / "config.json").write_text("not-json")
    degraded = watcher.watch_job(first_output, job_id=JOB_ID)[0]

    assert degraded.state is LiveStreamState.DEGRADED
    assert degraded.last_step_id == initial.last_step_id == 1
    assert degraded.model_name == initial.model_name == "gpt-5-mini"
    assert degraded.total_tokens == initial.total_tokens == 42
    assert degraded.estimated_cost_usd == initial.estimated_cost_usd == 0.25
    assert watcher.active_tail_count == 0

    second_output = tmp_path / "second-job"
    second_trial = _trial(second_output, "second", message="other job")
    assert (
        watcher.watch_job(second_output, job_id=JOB_ID)[0].state
        is LiveStreamState.RUNNING
    )
    assert watcher.active_tail_count == 1

    (second_trial / "config.json").unlink()
    missing = watcher.watch_job(second_output, job_id=JOB_ID)
    assert len(missing) == 1 and missing[0].state is LiveStreamState.DEGRADED
    assert watcher.active_tail_count == 0

    (first_trial / "config.json").write_text(
        json.dumps({"agent": {"name": "codex", "model_name": "gpt-5-mini"}})
    )
    resumed = watcher.watch_job(first_output, job_id=JOB_ID)[0]
    assert resumed.state is LiveStreamState.RUNNING
    assert [step["message"] for step in read_steps(first_trial)] == ["publish once"]


@pytest.mark.parametrize("unavailable", ["removed", "unsafe_config"])
def test_disappeared_or_unsafe_trial_releases_capacity_without_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unavailable: str
) -> None:
    monkeypatch.setattr(native_tail_module, "MAX_ACTIVE_TAILS", 1)
    first_output = tmp_path / "first-job"
    first_trial = _trial(first_output, "first", message="publish once")
    watcher = TrialWatcher()
    assert watcher.watch_job(first_output, job_id=JOB_ID)[0].last_step_id == 1
    assert watcher.active_tail_count == 1

    saved = tmp_path / "saved-first"
    if unavailable == "removed":
        first_trial.rename(saved)
    else:
        (first_trial / "config.json").chmod(0o666)

    unavailable_result = watcher.watch_job(first_output, job_id=JOB_ID)
    if unavailable == "removed":
        assert unavailable_result == []
    else:
        assert len(unavailable_result) == 1
        assert unavailable_result[0].state is LiveStreamState.DEGRADED
    assert watcher.active_tail_count == 0

    second_output = tmp_path / "second-job"
    second_trial = _trial(second_output, "second", message="other job")
    assert (
        watcher.watch_job(second_output, job_id=JOB_ID)[0].state
        is LiveStreamState.RUNNING
    )
    (second_trial / "config.json").unlink()
    watcher.watch_job(second_output, job_id=JOB_ID)

    if unavailable == "removed":
        saved.rename(first_trial)
    else:
        (first_trial / "config.json").chmod(0o644)
    resumed = watcher.watch_job(first_output, job_id=JOB_ID)[0]
    assert resumed.last_step_id == 1
    assert [step["message"] for step in read_steps(first_trial)] == ["publish once"]


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo"])
def test_unsafe_config_is_never_read_or_published(tmp_path: Path, kind: str) -> None:
    output = tmp_path / "job"
    trial = output / "unsafe-config"
    trial.mkdir(parents=True)
    outside = tmp_path / "outside.json"
    secret = "sk-test-outside-config-secret-123456789"
    outside.write_text(json.dumps({"agent": {"name": "codex", "secret": secret}}))
    config = trial / "config.json"
    if kind == "symlink":
        config.symlink_to(outside)
    elif kind == "hardlink":
        os.link(outside, config)
    else:
        os.mkfifo(config)

    watched = TrialWatcher().watch_job(output, job_id=JOB_ID)

    assert len(watched) == 1
    assert watched[0].state is LiveStreamState.DEGRADED
    assert watched[0].detail == "trial configuration is unavailable"
    assert secret not in watched[0].model_dump_json()


def test_symlink_trial_is_skipped_without_touching_its_target(tmp_path: Path) -> None:
    output = tmp_path / "job"
    output.mkdir()
    outside = _trial(tmp_path, "outside", message="private")
    (output / "linked-trial").symlink_to(outside, target_is_directory=True)

    watched = TrialWatcher().watch_job(output, job_id=JOB_ID)

    assert watched == []
    assert not (outside / ".ge-live").exists()


def test_discovery_bound_fails_closed_before_any_trial_is_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / "job"
    first = _trial(output, "first", message="one")
    second = _trial(output, "second", message="two")
    monkeypatch.setattr(watcher_module, "MAX_TRIALS", 1)

    watched = TrialWatcher().watch_job(output, job_id=JOB_ID)

    assert watched == []
    assert read_meta(first) is None
    assert read_meta(second) is None


def test_one_publication_failure_does_not_hide_a_sibling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / "job"
    failed = _trial(output, "a-failed", message="one")
    healthy = _trial(output, "b-healthy", message="two")
    publisher = LiveTrialPublisher()
    original_publish = publisher.publish

    def fail_first(trial: Path, **kwargs):
        if trial.name == failed.name:
            raise OSError("injected publication failure")
        return original_publish(trial, **kwargs)

    monkeypatch.setattr(publisher, "publish", fail_first)

    watched = TrialWatcher(publisher=publisher).watch_job(output, job_id=JOB_ID)

    assert [meta.trial_name for meta in watched] == [healthy.name]
    assert read_meta(failed) is None
    assert read_meta(healthy) == watched[0]


def test_symlink_output_root_is_refused_without_outside_mutation(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside"
    trial = _trial(outside, "real-trial", message="private")
    linked = tmp_path / "linked-output"
    linked.symlink_to(outside, target_is_directory=True)

    watched = TrialWatcher().watch_job(linked, job_id=JOB_ID)

    assert watched == []
    assert read_meta(trial) is None


def test_world_writable_output_root_is_refused(tmp_path: Path) -> None:
    output = tmp_path / "job"
    trial = _trial(output, "real-trial", message="private")
    output.chmod(0o777)

    watched = TrialWatcher().watch_job(output, job_id=JOB_ID)

    assert watched == []
    assert read_meta(trial) is None


def test_retiring_a_job_releases_native_tail_capacity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(native_tail_module, "MAX_ACTIVE_TAILS", 1)
    watcher = TrialWatcher()
    first_output = tmp_path / "first-job"
    _trial(first_output, "first", message="one")
    second_output = tmp_path / "second-job"
    _trial(second_output, "second", message="two")
    assert watcher.watch_job(first_output, job_id=JOB_ID)[0].last_step_id == 1

    watcher.retire_job(first_output)

    assert watcher.active_tail_count == 0
    assert watcher.watch_job(second_output, job_id=JOB_ID)[0].last_step_id == 1


def test_the_watcher_hands_the_configured_task_to_the_stream(tmp_path: Path) -> None:
    """446: Harbor's trial config names the task (`{"task": {"path": ...}}`); the
    stream of a harness that never echoes its prompt opens on that instruction."""
    output = tmp_path / "jobs" / str(JOB_ID)
    claude = Path(__file__).parent / "fixtures" / "claude-code-2.1.190-stream.jsonl"
    trial = _trial(
        output, "task__abc", agent="claude-code", transcript=claude.read_text()
    )
    task = tmp_path / "bundle"
    task.mkdir()
    (task / "instruction.md").write_text("Fix the failing parser test.\n")
    config = json.loads((trial / "config.json").read_text())
    (trial / "config.json").write_text(
        json.dumps({**config, "task": {"path": str(task)}})
    )

    TrialWatcher().watch_job(output, job_id=JOB_ID)

    steps = read_steps(trial)
    assert (steps[0]["source"], steps[0]["message"]) == (
        "user",
        "Fix the failing parser test.\n",
    )
    assert steps[1]["source"] == "agent"


def test_a_relative_task_path_is_never_resolved_against_the_workers_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """446 (PR 442 review): an imported CLI run records a relative `task.path`
    (`data/harbor/...`); the worker's cwd is not Harbor's, so it names nothing here."""
    output = tmp_path / "jobs" / str(JOB_ID)
    claude = Path(__file__).parent / "fixtures" / "claude-code-2.1.190-stream.jsonl"
    trial = _trial(
        output, "task__abc", agent="claude-code", transcript=claude.read_text()
    )
    elsewhere = tmp_path / "cwd"
    (elsewhere / "data" / "task").mkdir(parents=True)
    (elsewhere / "data" / "task" / "instruction.md").write_text("someone else's task")
    monkeypatch.chdir(elsewhere)
    config = json.loads((trial / "config.json").read_text())
    (trial / "config.json").write_text(
        json.dumps({**config, "task": {"path": "data/task"}})
    )

    TrialWatcher().watch_job(output, job_id=JOB_ID)

    steps = read_steps(trial)
    assert steps[0]["source"] == "agent"
    assert all("someone else's task" not in step["message"] for step in steps)
