"""STA-1680: step-aware live publication across Harbor archive and verifier moves."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

import ge_core.live.native_tail as native_tail_module
import ge_core.live.publisher as publisher_module
import ge_core.live_trajectory as live_trajectory_module
from ge_cli_core.scrubber import Scrubber
from ge_core.gcp_batch.objects import LocalNamedObjectStore
from ge_core.live.publisher import LiveTrialPublisher
from ge_core.live.watcher import TrialWatcher
from ge_core.live_relay import LiveRelayPush, LiveRelayReader
from ge_core.live_trajectory import (
    LiveStreamState,
    read_latest_step_batch,
    read_meta,
    read_step_records,
    read_steps,
)

pytestmark = pytest.mark.usefixtures("private_umask")

SECRET = "sk-live-secret-token-0123456789abcdef"


def _claude_init(session_id: str = "s1") -> str:
    """One Claude Code stream-json system init line."""
    return json.dumps(
        {
            "type": "system",
            "subtype": "init",
            "session_id": session_id,
            "model": "claude-sonnet-4-5",
            "claude_code_version": "2.0.0",
        },
        separators=(",", ":"),
    )


def _claude_result() -> str:
    """One Claude Code result line flushing the completed turn."""
    return (
        json.dumps({"type": "result", "subtype": "success"}, separators=(",", ":"))
        + "\n"
    )


def _claude_tool_turn(
    call_id: str, text: str, command: str, output: str, *, finish: bool = False
) -> str:
    """One complete Claude Code assistant turn with a Bash tool call and result."""
    assistant = json.dumps(
        {
            "type": "assistant",
            "message": {
                "id": f"msg_{call_id}",
                "model": "claude-sonnet-4-5",
                "content": [
                    {"type": "text", "text": text},
                    {
                        "type": "tool_use",
                        "id": call_id,
                        "name": "Bash",
                        "input": {"command": command},
                    },
                ],
                "usage": {"input_tokens": 10, "output_tokens": 5},
            },
        },
        separators=(",", ":"),
    )
    tool_result = json.dumps(
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": call_id,
                        "content": output,
                    }
                ],
            },
        },
        separators=(",", ":"),
    )
    return f"{assistant}\n{tool_result}\n" + (_claude_result() if finish else "")


def _claude_buffered_turn(call_id: str, text: str) -> str:
    """A final Claude Code turn with an unanswered tool call held until final=True."""
    return (
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "id": f"msg_{call_id}",
                    "model": "claude-sonnet-4-5",
                    "content": [
                        {"type": "text", "text": text},
                        {
                            "type": "tool_use",
                            "id": call_id,
                            "name": "Bash",
                            "input": {"command": "echo final"},
                        },
                    ],
                },
            },
            separators=(",", ":"),
        )
        + "\n"
    )


def _codex_event(event_type: str, payload: dict[str, Any], *, ts: str = "t1") -> str:
    """One Codex rollout JSONL line."""
    return json.dumps(
        {"timestamp": ts, "type": event_type, "payload": payload},
        separators=(",", ":"),
    )


def _codex_message(role: str, text: str, *, ts: str = "t1") -> str:
    """One Codex response_item message line."""
    return _codex_event(
        "response_item",
        {"type": "message", "role": role, "content": [{"text": text}]},
        ts=ts,
    )


def _codex_token_count(total: int) -> str:
    """One Codex token_count line flushing the preceding pending turn."""
    return _codex_event(
        "event_msg",
        {
            "type": "token_count",
            "info": {"total_token_usage": {"total_tokens": total}},
        },
    )


def _make_multistep_task(
    root: Path,
    steps: list[tuple[str, str]],
    *,
    live_log: str | None = None,
) -> Path:
    """Create a Harbor multi-step task bundle with declared steps in order."""
    task = root / "task"
    task.mkdir(parents=True)
    toml_lines = ['version = "1.0"']
    if live_log is not None:
        toml_lines.extend(["", "[metadata.ge]", f'live_log = "{live_log}"'])
    for name, prompt in steps:
        toml_lines.extend(["", "[[steps]]", f'name = "{name}"'])
        step_dir = task / "steps" / name
        step_dir.mkdir(parents=True)
        (step_dir / "instruction.md").write_text(prompt, encoding="utf-8")
    (task / "task.toml").write_text("\n".join(toml_lines) + "\n", encoding="utf-8")
    return task


def _make_trial(
    output_dir: Path,
    task_dir: Path,
    *,
    trial_name: str = "task__trial",
    agent_name: str = "claude-code",
    resume_trajectory: bool = False,
) -> Path:
    """Create a Harbor trial folder with validated config.json."""
    trial = output_dir / trial_name
    (trial / "agent").mkdir(parents=True)
    (trial / "verifier").mkdir(parents=True)
    config: dict[str, Any] = {
        "task": {"path": str(task_dir)},
        "agent": {
            "name": agent_name,
            "model_name": "claude-sonnet-4-5",
            "resume_trajectory": resume_trajectory,
        },
    }
    (trial / "config.json").write_text(json.dumps(config), encoding="utf-8")
    return trial


def _start_step_dirs(trial: Path, step_name: str) -> None:
    """Mirror Harbor MultiStepTrial._create_step_dirs(step)."""
    (trial / "steps" / step_name / "agent").mkdir(parents=True, exist_ok=True)
    (trial / "steps" / step_name / "verifier").mkdir(parents=True, exist_ok=True)


def _move_contents(src: Path, dst: Path) -> None:
    """Move all directory entries from *src* into *dst*, leaving *src* empty."""
    dst.mkdir(parents=True, exist_ok=True)
    if not src.exists():
        return
    for item in list(src.iterdir()):
        shutil.move(str(item), dst / item.name)


def _archive_step(trial: Path, step_name: str, *, preserve_agent: bool = False) -> None:
    """Mirror Harbor MultiStepTrial._archive_step_outputs(step)."""
    _move_contents(trial / "verifier", trial / "steps" / step_name / "verifier")
    if preserve_agent:
        if (trial / "agent").exists() and any((trial / "agent").iterdir()):
            shutil.copytree(
                trial / "agent",
                trial / "steps" / step_name / "agent",
                symlinks=True,
                dirs_exist_ok=True,
            )
    else:
        _move_contents(trial / "agent", trial / "steps" / step_name / "agent")


def _relay_steps(
    output_dir: Path,
    store: LocalNamedObjectStore,
    push: LiveRelayPush,
    reader: LiveRelayReader,
    trial_name: str = "task__trial",
) -> list[dict[str, Any]]:
    """Sync the local trial to the relay store and read all steps from start."""

    async def _run() -> list[dict[str, Any]]:
        """Push local batches to the store and read every step from sequence 0."""
        await push.sync(output_dir)
        steps, _seq = await reader.steps(trial_name, after_sequence=0, after_step=0)
        return steps

    return asyncio.run(_run())


def test_inplace_verifier_transitions_keep_step2_turns_and_declared_order(
    tmp_path: Path,
) -> None:
    """Repro 1C-i: non-alphabetical steps with in-place verifier on both steps."""
    output_dir = tmp_path / "jobs"
    output_dir.mkdir()
    task = _make_multistep_task(
        tmp_path,
        [("zebra", "Prompt for zebra.\n"), ("alpha", "Prompt for alpha.\n")],
    )
    trial = _make_trial(output_dir, task, agent_name="claude-code")
    job_id = uuid4()
    watcher = TrialWatcher()
    store = LocalNamedObjectStore(tmp_path / "relay")
    push = LiveRelayPush(store, job_id=job_id, phase="agent")
    reader = LiveRelayReader(store, job_id=job_id, phase="agent")

    # Step 1 (zebra): agent writes turn 1 + buffered final turn 2.
    _start_step_dirs(trial, "zebra")
    log = trial / "agent" / "claude-code.txt"
    log.write_text(
        _claude_init("z1")
        + "\n"
        + _claude_tool_turn("c1", "[zebra] lead runs build", "make build", "built ok")
        + _claude_buffered_turn("c2", "[zebra] lead buffered final"),
        encoding="utf-8",
    )
    watcher.watch_job(output_dir, job_id=job_id, drain=True, raise_on_error=True)

    # Step 1 verifier runs in place (with judge "quality").
    (trial / "verifier" / "test-stdout.txt").write_text(
        "zebra verifier passed\n", encoding="utf-8"
    )
    (trial / "verifier" / "reward-details.json").write_text(
        json.dumps({"quality": {"kind": "llm", "status": "scored", "attempts": 1}}),
        encoding="utf-8",
    )
    watcher.watch_job(output_dir, job_id=job_id, drain=True, raise_on_error=True)
    _relay_steps(output_dir, store, push, reader)

    # Harbor archives zebra and starts step 2 (alpha).
    _archive_step(trial, "zebra")
    _start_step_dirs(trial, "alpha")
    (trial / "agent" / "claude-code.txt").write_text(
        _claude_init("a1")
        + "\n"
        + _claude_tool_turn("c1", "[alpha] lead runs tests", "pytest", "2 passed")
        + _claude_buffered_turn("c2", "[alpha] lead buffered final"),
        encoding="utf-8",
    )
    watcher.watch_job(output_dir, job_id=job_id, drain=True, raise_on_error=True)

    # Step 2 verifier runs in place with the SAME judge label and status.
    (trial / "verifier" / "test-stdout.txt").write_text(
        "alpha verifier passed\n", encoding="utf-8"
    )
    (trial / "verifier" / "reward-details.json").write_text(
        json.dumps({"quality": {"kind": "llm", "status": "scored", "attempts": 1}}),
        encoding="utf-8",
    )
    watcher.watch_job(output_dir, job_id=job_id, drain=True, raise_on_error=True)

    # Harbor archives alpha and removes empty mount dirs.
    _archive_step(trial, "alpha")
    (trial / "agent").rmdir()
    (trial / "verifier").rmdir()
    watcher.watch_job(
        output_dir, job_id=job_id, drain=True, raise_on_error=True, final=True
    )

    steps = _relay_steps(output_dir, store, push, reader)
    assert [s["step_id"] for s in steps] == list(range(1, len(steps) + 1))

    summary = [
        (s["source"], s["message"], (s.get("extra") or {}).get("trajectory_name"))
        for s in steps
    ]
    assert summary == [
        ("user", "Prompt for zebra.\n", "steps/zebra"),
        ("agent", "[zebra] lead runs build", "steps/zebra"),
        ("agent", "[zebra] lead buffered final", "steps/zebra"),
        ("system", "Verifier started.", "steps/zebra"),
        ("system", "zebra verifier passed\n", "steps/zebra"),
        (
            "system",
            "Judge quality scored after 1 attempt (0 retries).",
            "steps/zebra",
        ),
        ("user", "Prompt for alpha.\n", "steps/alpha"),
        ("agent", "[alpha] lead runs tests", "steps/alpha"),
        ("agent", "[alpha] lead buffered final", "steps/alpha"),
        ("system", "Verifier started.", "steps/alpha"),
        ("system", "alpha verifier passed\n", "steps/alpha"),
        (
            "system",
            "Judge quality scored after 1 attempt (0 retries).",
            "steps/alpha",
        ),
    ]
    # Verify tool calls and observations arrived intact in both steps.
    assert steps[1]["tool_calls"][0]["function_name"] == "Bash"
    assert steps[1]["observation"]["results"][0]["content"] == "built ok"
    assert steps[7]["tool_calls"][0]["function_name"] == "Bash"
    assert steps[7]["observation"]["results"][0]["content"] == "2 passed"


def test_archive_without_verifier_flushes_buffered_turn_and_late_watcher_replays(
    tmp_path: Path,
) -> None:
    """Repro 1C-ii: live watcher keeps buffered turn; late watcher replays in order."""
    task = _make_multistep_task(
        tmp_path,
        [("zebra", "Prompt for zebra.\n"), ("alpha", "Prompt for alpha.\n")],
    )
    # 1) Live watcher across archive without verifier.
    live_out = tmp_path / "live_jobs"
    live_out.mkdir()
    live_trial = _make_trial(live_out, task, agent_name="claude-code")
    job_id = uuid4()
    watcher = TrialWatcher()

    _start_step_dirs(live_trial, "zebra")
    (live_trial / "agent" / "claude-code.txt").write_text(
        _claude_init("z1")
        + "\n"
        + _claude_tool_turn("c1", "[zebra] step1 turn", "ls", "file.py")
        + _claude_buffered_turn("c2", "[zebra] step1 buffered final"),
        encoding="utf-8",
    )
    watcher.watch_job(live_out, job_id=job_id, drain=True, raise_on_error=True)

    _archive_step(live_trial, "zebra")
    _start_step_dirs(live_trial, "alpha")
    (live_trial / "agent" / "claude-code.txt").write_text(
        _claude_init("a1")
        + "\n"
        + _claude_tool_turn(
            "c3", "[alpha] step2 turn", "cat file.py", "ok", finish=True
        ),
        encoding="utf-8",
    )
    watcher.watch_job(live_out, job_id=job_id, drain=True, raise_on_error=True)

    live_summary = [
        (s["source"], s["message"], (s.get("extra") or {}).get("trajectory_name"))
        for s in read_steps(live_trial)
    ]
    assert live_summary == [
        ("user", "Prompt for zebra.\n", "steps/zebra"),
        ("agent", "[zebra] step1 turn", "steps/zebra"),
        ("agent", "[zebra] step1 buffered final", "steps/zebra"),
        ("user", "Prompt for alpha.\n", "steps/alpha"),
        ("agent", "[alpha] step2 turn", "steps/alpha"),
    ]

    # 2) Late-starting watcher starts after zebra archived and alpha is active.
    late_out = tmp_path / "late_jobs"
    late_out.mkdir()
    late_trial = _make_trial(late_out, task, agent_name="claude-code")
    _start_step_dirs(late_trial, "zebra")
    (late_trial / "agent" / "claude-code.txt").write_text(
        _claude_init("z1")
        + "\n"
        + _claude_tool_turn("c1", "[zebra] step1 turn", "ls", "file.py")
        + _claude_buffered_turn("c2", "[zebra] step1 buffered final"),
        encoding="utf-8",
    )
    _archive_step(late_trial, "zebra")
    _start_step_dirs(late_trial, "alpha")
    (late_trial / "agent" / "claude-code.txt").write_text(
        _claude_init("a1")
        + "\n"
        + _claude_tool_turn(
            "c3", "[alpha] step2 turn", "cat file.py", "ok", finish=True
        ),
        encoding="utf-8",
    )

    late_job = uuid4()
    store = LocalNamedObjectStore(tmp_path / "late_relay")
    push = LiveRelayPush(store, job_id=late_job, phase="agent")
    reader = LiveRelayReader(store, job_id=late_job, phase="agent")
    TrialWatcher().watch_job(late_out, job_id=late_job, drain=True, raise_on_error=True)
    late_steps = _relay_steps(late_out, store, push, reader)
    late_summary = [
        (s["source"], s["message"], (s.get("extra") or {}).get("trajectory_name"))
        for s in late_steps
    ]
    assert late_summary == live_summary


def test_agent_live_log_moved_into_step_archives_keeps_repeated_members_across_steps(
    tmp_path: Path,
) -> None:
    """Repro 2B (agent/team.log): repeated members lead/worker across archived steps."""
    output_dir = tmp_path / "jobs"
    output_dir.mkdir()
    task = _make_multistep_task(
        tmp_path,
        [("zebra", "Zebra team prompt.\n"), ("alpha", "Alpha team prompt.\n")],
        live_log="agent/team.log",
    )
    trial = _make_trial(output_dir, task, agent_name="team-harness")
    job_id = uuid4()
    scrub = Scrubber([SECRET])
    watcher = TrialWatcher()

    _start_step_dirs(trial, "zebra")
    (trial / "agent" / "team.log").write_text(
        f"10:00:01  lead  says  zebra start {SECRET}\n"
        "10:00:02  worker  says  zebra partial " + SECRET[:8],
        encoding="utf-8",
    )
    watcher.watch_job(
        output_dir, job_id=job_id, scrub=scrub, drain=True, raise_on_error=True
    )

    # Archive zebra without verifier -> held prefix SECRET[:8] flushes on archive.
    _archive_step(trial, "zebra")
    _start_step_dirs(trial, "alpha")
    (trial / "agent" / "team.log").write_text(
        "10:01:01  lead  says  alpha start\n10:01:02  worker  says  alpha done\n",
        encoding="utf-8",
    )
    # Restart watcher across the transition.
    TrialWatcher().watch_job(
        output_dir, job_id=job_id, scrub=scrub, drain=True, raise_on_error=True
    )

    steps = read_steps(trial)
    assert all(SECRET not in s["message"] for s in steps)
    agent_steps = [
        (s["message"], (s.get("extra") or {}).get("trajectory_name"))
        for s in steps
        if s["source"] == "agent"
    ]
    zebra_text = "".join(msg for msg, tag in agent_steps if tag == "steps/zebra")
    alpha_text = "".join(msg for msg, tag in agent_steps if tag == "steps/alpha")
    assert "10:00:01  lead  says  zebra start [redacted" in zebra_text
    assert f"10:00:02  worker  says  zebra partial {SECRET[:8]}" in zebra_text
    assert alpha_text == (
        "10:01:01  lead  says  alpha start\n10:01:02  worker  says  alpha done\n"
    )
    user_steps = [
        (s["message"], (s.get("extra") or {}).get("trajectory_name"))
        for s in steps
        if s["source"] == "user"
    ]
    assert user_steps == [
        ("Zebra team prompt.\n", "steps/zebra"),
        ("Alpha team prompt.\n", "steps/alpha"),
    ]


def test_root_live_log_continues_across_verifiers_without_replay_or_guess(
    tmp_path: Path,
) -> None:
    """Repro 2B (live/combined.log): no replay, no guessed step, scrubs split secret."""
    output_dir = tmp_path / "jobs"
    output_dir.mkdir()
    task = _make_multistep_task(
        tmp_path,
        [("zebra", "Zebra prompt.\n"), ("alpha", "Alpha prompt.\n")],
        live_log="live/combined.log",
    )
    trial = _make_trial(output_dir, task, agent_name="team-harness")
    (trial / "live").mkdir()
    combined = trial / "live" / "combined.log"
    job_id = uuid4()
    scrub = Scrubber([SECRET])
    watcher = TrialWatcher()
    store = LocalNamedObjectStore(tmp_path / "relay")
    push = LiveRelayPush(store, job_id=job_id, phase="agent")
    reader = LiveRelayReader(store, job_id=job_id, phase="agent")

    # Step 1 (zebra) writes combined log ending mid-secret!
    _start_step_dirs(trial, "zebra")
    cut = 12
    combined.write_text(
        f"10:00:01  lead  says  zebra work\n10:00:02  worker  key  {SECRET[:cut]}",
        encoding="utf-8",
    )
    watcher.watch_job(
        output_dir, job_id=job_id, scrub=scrub, drain=True, raise_on_error=True
    )

    # Step 1 verifier runs in place (must not flush split secret in root combined log).
    (trial / "verifier" / "test-stdout.txt").write_text("zebra ok\n", encoding="utf-8")
    watcher.watch_job(
        output_dir, job_id=job_id, scrub=scrub, drain=True, raise_on_error=True
    )
    mid_steps = read_steps(trial)
    assert all(SECRET[:cut] not in s["message"] for s in mid_steps)

    # Harbor archives zebra (live/combined.log stays at root!) and starts alpha.
    _archive_step(trial, "zebra")
    _start_step_dirs(trial, "alpha")
    with combined.open("a", encoding="utf-8") as handle:
        handle.write(
            f"{SECRET[cut:]} end\n"
            "10:01:01  lead  says  alpha work\n"
            "10:01:02  worker  says  alpha done\n"
        )
    # Restart watcher before step 2 to prove durable cursor recovery on root live_log.
    TrialWatcher().watch_job(
        output_dir, job_id=job_id, scrub=scrub, drain=True, raise_on_error=True
    )

    # Step 2 verifier runs in place.
    (trial / "verifier" / "test-stdout.txt").write_text("alpha ok\n", encoding="utf-8")
    TrialWatcher().watch_job(
        output_dir,
        job_id=job_id,
        scrub=scrub,
        drain=True,
        raise_on_error=True,
        final=True,
    )

    steps = _relay_steps(output_dir, store, push, reader)
    agent_steps = [s for s in steps if s["source"] == "agent"]
    # Combined root log lines must NEVER carry a guessed trajectory_name.
    assert all("trajectory_name" not in (s.get("extra") or {}) for s in agent_steps)
    joined_agent = "".join(s["message"] for s in agent_steps)
    assert joined_agent.count("10:00:01  lead  says  zebra work\n") == 1
    assert joined_agent.count("10:01:01  lead  says  alpha work\n") == 1
    assert joined_agent.count("10:01:02  worker  says  alpha done\n") == 1
    assert SECRET[:cut] not in joined_agent
    assert SECRET not in joined_agent
    assert "[redacted" in joined_agent and " end\n" in joined_agent

    verifier_steps = [
        (s["message"], (s.get("extra") or {}).get("trajectory_name"))
        for s in steps
        if s["source"] == "system"
    ]
    assert verifier_steps == [
        ("Verifier started.", "steps/zebra"),
        ("zebra ok\n", "steps/zebra"),
        ("Verifier started.", "steps/alpha"),
        ("alpha ok\n", "steps/alpha"),
    ]


def test_mid_move_verifier_archived_before_agent_keeps_agent_before_verifier(
    tmp_path: Path,
) -> None:
    """Harbor moves verifier/ before agent/; mid-move keeps agent before verifier."""
    output_dir = tmp_path / "jobs"
    output_dir.mkdir()
    task = _make_multistep_task(
        tmp_path,
        [("zebra", "Zebra prompt.\n"), ("alpha", "Alpha prompt.\n")],
    )
    trial = _make_trial(output_dir, task, agent_name="claude-code")
    job_id = uuid4()
    watcher = TrialWatcher()

    _start_step_dirs(trial, "zebra")
    (trial / "agent" / "claude-code.txt").write_text(
        _claude_init("z1")
        + "\n"
        + _claude_tool_turn("c1", "[zebra] turn1", "pwd", "/app")
        + _claude_buffered_turn("c2", "[zebra] buffered final"),
        encoding="utf-8",
    )
    (trial / "verifier" / "test-stdout.txt").write_text(
        "zebra verified\n", encoding="utf-8"
    )
    # Mid-move: verifier moved into steps/zebra/verifier, agent still at root.
    _move_contents(trial / "verifier", trial / "steps" / "zebra" / "verifier")

    watcher.watch_job(output_dir, job_id=job_id, drain=True, raise_on_error=True)

    # Now Harbor finishes moving agent into steps/zebra/agent.
    _move_contents(trial / "agent", trial / "steps" / "zebra" / "agent")
    watcher.watch_job(output_dir, job_id=job_id, drain=True, raise_on_error=True)

    summary = [
        (s["source"], s["message"], (s.get("extra") or {}).get("trajectory_name"))
        for s in read_steps(trial)
    ]
    assert summary == [
        ("user", "Zebra prompt.\n", "steps/zebra"),
        ("agent", "[zebra] turn1", "steps/zebra"),
        ("agent", "[zebra] buffered final", "steps/zebra"),
        ("system", "Verifier started.", "steps/zebra"),
        ("system", "zebra verified\n", "steps/zebra"),
    ]


def test_skipped_steps_emit_no_bogus_instruction_and_continue_to_next_step(
    tmp_path: Path,
) -> None:
    """Exit-78 agent-skipped step (verifier only) and empty step skip cleanly."""
    output_dir = tmp_path / "jobs"
    output_dir.mkdir()
    task = _make_multistep_task(
        tmp_path,
        [
            ("zebra", "Zebra prompt.\n"),
            ("middle", "Middle prompt.\n"),
            ("alpha", "Alpha prompt.\n"),
        ],
    )
    trial = _make_trial(output_dir, task, agent_name="claude-code")
    job_id = uuid4()

    # zebra: exit 78 -> empty agent/, verifier ran and archived.
    _start_step_dirs(trial, "zebra")
    (trial / "steps" / "zebra" / "verifier" / "test-stdout.txt").write_text(
        "zebra skipped-agent verifier\n", encoding="utf-8"
    )
    # middle: setup failed -> both agent/ and verifier/ empty.
    _start_step_dirs(trial, "middle")
    # alpha: active step runs agent normally.
    _start_step_dirs(trial, "alpha")
    (trial / "agent" / "claude-code.txt").write_text(
        _claude_init("a1")
        + "\n"
        + _claude_tool_turn("c1", "[alpha] ran", "echo hi", "hi", finish=True),
        encoding="utf-8",
    )

    TrialWatcher().watch_job(output_dir, job_id=job_id, drain=True, raise_on_error=True)

    summary = [
        (s["source"], s["message"], (s.get("extra") or {}).get("trajectory_name"))
        for s in read_steps(trial)
    ]
    assert summary == [
        ("system", "Verifier started.", "steps/zebra"),
        ("system", "zebra skipped-agent verifier\n", "steps/zebra"),
        ("user", "Alpha prompt.\n", "steps/alpha"),
        ("agent", "[alpha] ran", "steps/alpha"),
    ]


def test_missing_first_step_dir_and_undeclared_step_never_guess(
    tmp_path: Path,
) -> None:
    """Missing first step dir or undeclared dir prevents guessed label/instruction."""
    task = _make_multistep_task(
        tmp_path,
        [("zebra", "Zebra prompt.\n"), ("alpha", "Alpha prompt.\n")],
    )

    # Case 1: steps/alpha/ exists, but steps/zebra/ (first declared step) is missing!
    out1 = tmp_path / "out1"
    out1.mkdir()
    trial1 = _make_trial(out1, task, agent_name="claude-code")
    _start_step_dirs(trial1, "alpha")
    (trial1 / "agent" / "claude-code.txt").write_text(
        _claude_init("x1")
        + "\n"
        + _claude_tool_turn("c1", "root turn", "echo 1", "1", finish=True),
        encoding="utf-8",
    )
    TrialWatcher().watch_job(out1, job_id=uuid4(), drain=True, raise_on_error=True)
    steps1 = read_steps(trial1)
    assert [(s["source"], s["message"]) for s in steps1] == [("agent", "root turn")]
    assert "trajectory_name" not in (steps1[0].get("extra") or {})

    # Case 2: undeclared steps/mystery/ exists beside steps/zebra/.
    out2 = tmp_path / "out2"
    out2.mkdir()
    trial2 = _make_trial(out2, task, agent_name="claude-code")
    _start_step_dirs(trial2, "zebra")
    (trial2 / "steps" / "mystery").mkdir(parents=True)
    (trial2 / "agent" / "claude-code.txt").write_text(
        _claude_init("x2")
        + "\n"
        + _claude_tool_turn("c1", "ambiguous turn", "echo 2", "2", finish=True),
        encoding="utf-8",
    )
    TrialWatcher().watch_job(out2, job_id=uuid4(), drain=True, raise_on_error=True)
    steps2 = read_steps(trial2)
    assert [(s["source"], s["message"]) for s in steps2] == [
        ("agent", "ambiguous turn")
    ]
    assert "trajectory_name" not in (steps2[0].get("extra") or {})


def test_preserved_cumulative_copies_live_late_partial_and_control(
    tmp_path: Path,
) -> None:
    """resume_trajectory=True emits each delta once; normal steps do not skip."""
    task = _make_multistep_task(
        tmp_path,
        [("zebra", "Zebra prompt.\n"), ("alpha", "Alpha prompt.\n")],
    )
    step1_body = (
        _claude_init("r1")
        + "\n"
        + _claude_tool_turn("c1", "[zebra] turn1", "echo 1", "1")
        + _claude_buffered_turn("c2", "[zebra] buffered")
    )
    step2_append = _claude_tool_turn(
        "c3", "[alpha] resumed turn", "echo 2", "2", finish=True
    )

    # 1) Live watch with partial copy window before full copytree finishes.
    live_out = tmp_path / "live_cum"
    live_out.mkdir()
    live_trial = _make_trial(
        live_out, task, agent_name="claude-code", resume_trajectory=True
    )
    job_id = uuid4()
    watcher = TrialWatcher()
    _start_step_dirs(live_trial, "zebra")
    root_log = live_trial / "agent" / "claude-code.txt"
    root_log.write_text(step1_body, encoding="utf-8")
    watcher.watch_job(live_out, job_id=job_id, drain=True, raise_on_error=True)

    # Partial copy in flight (truncated prefix in steps/zebra/agent/).
    archived_copy = live_trial / "steps" / "zebra" / "agent" / "claude-code.txt"
    archived_copy.write_bytes(step1_body.encode("utf-8")[: len(step1_body) // 3])
    meta_partial = watcher.watch_job(
        live_out, job_id=job_id, drain=True, raise_on_error=True
    )[0]
    assert meta_partial.state is LiveStreamState.RUNNING

    # Complete copytree, then start alpha appending to the SAME root log.
    archived_copy.write_text(step1_body, encoding="utf-8")
    _start_step_dirs(live_trial, "alpha")
    with root_log.open("a", encoding="utf-8") as handle:
        handle.write(step2_append)
    watcher.watch_job(live_out, job_id=job_id, drain=True, raise_on_error=True)

    live_summary = [
        (s["source"], s["message"], (s.get("extra") or {}).get("trajectory_name"))
        for s in read_steps(live_trial)
    ]
    assert live_summary == [
        ("user", "Zebra prompt.\n", "steps/zebra"),
        ("agent", "[zebra] turn1", "steps/zebra"),
        ("agent", "[zebra] buffered", "steps/zebra"),
        ("user", "Alpha prompt.\n", "steps/alpha"),
        ("agent", "[alpha] resumed turn", "steps/alpha"),
    ]

    # 2) Late-starting watcher on preserved cumulative copies (no prior .ge-live/).
    late_out = tmp_path / "late_cum"
    late_out.mkdir()
    late_trial = _make_trial(
        late_out, task, agent_name="claude-code", resume_trajectory=True
    )
    _start_step_dirs(late_trial, "zebra")
    (late_trial / "steps" / "zebra" / "agent" / "claude-code.txt").write_text(
        step1_body, encoding="utf-8"
    )
    _start_step_dirs(late_trial, "alpha")
    (late_trial / "agent" / "claude-code.txt").write_text(
        step1_body + step2_append, encoding="utf-8"
    )
    TrialWatcher().watch_job(late_out, job_id=uuid4(), drain=True, raise_on_error=True)
    late_summary = [
        (s["source"], s["message"], (s.get("extra") or {}).get("trajectory_name"))
        for s in read_steps(late_trial)
    ]
    assert late_summary == live_summary

    # 3) Control: resume_trajectory=False with identical opening lines keeps both.
    raw_task = _make_multistep_task(
        tmp_path / "raw_ctrl",
        [("zebra", "Zebra.\n"), ("alpha", "Alpha.\n")],
        live_log="agent/team.log",
    )
    ctrl_out = tmp_path / "ctrl_out"
    ctrl_out.mkdir()
    ctrl_trial = _make_trial(
        ctrl_out, raw_task, agent_name="team-harness", resume_trajectory=False
    )
    _start_step_dirs(ctrl_trial, "zebra")
    (ctrl_trial / "steps" / "zebra" / "agent" / "team.log").write_text(
        "10:00:01  lead  banner\n", encoding="utf-8"
    )
    _start_step_dirs(ctrl_trial, "alpha")
    (ctrl_trial / "agent" / "team.log").write_text(
        "10:00:01  lead  banner\n10:00:02  lead  step2\n", encoding="utf-8"
    )
    TrialWatcher().watch_job(ctrl_out, job_id=uuid4(), drain=True, raise_on_error=True)
    agent_msgs = [
        (s["message"], (s.get("extra") or {}).get("trajectory_name"))
        for s in read_steps(ctrl_trial)
        if s["source"] == "agent"
    ]
    assert agent_msgs == [
        ("10:00:01  lead  banner\n", "steps/zebra"),
        ("10:00:01  lead  banner\n10:00:02  lead  step2\n", "steps/alpha"),
    ]


def test_cumulative_raw_log_holds_split_secret_across_steps_until_complete(
    tmp_path: Path,
) -> None:
    """With resume_trajectory=True, a raw split secret across steps scrubs whole."""
    output_dir = tmp_path / "jobs"
    output_dir.mkdir()
    task = _make_multistep_task(
        tmp_path,
        [("zebra", "Zebra.\n"), ("alpha", "Alpha.\n")],
        live_log="agent/team.log",
    )
    trial = _make_trial(
        output_dir, task, agent_name="team-harness", resume_trajectory=True
    )
    job_id = uuid4()
    scrub = Scrubber([SECRET])
    watcher = TrialWatcher()
    cut = 12

    _start_step_dirs(trial, "zebra")
    root_log = trial / "agent" / "team.log"
    root_log.write_text(f"10:00:01  lead  {SECRET[:cut]}", encoding="utf-8")
    watcher.watch_job(
        output_dir, job_id=job_id, scrub=scrub, drain=True, raise_on_error=True
    )

    _archive_step(trial, "zebra", preserve_agent=True)
    _start_step_dirs(trial, "alpha")
    with root_log.open("a", encoding="utf-8") as handle:
        handle.write(f"{SECRET[cut:]} done\n")
    watcher.watch_job(
        output_dir,
        job_id=job_id,
        scrub=scrub,
        drain=True,
        raise_on_error=True,
        final=True,
    )

    agent_text = "".join(
        s["message"] for s in read_steps(trial) if s["source"] == "agent"
    )
    assert SECRET[:cut] not in agent_text
    assert SECRET not in agent_text
    assert "10:00:01  lead  [redacted" in agent_text
    assert agent_text.endswith(" done\n")


def test_codex_sessions_multistep_flushes_pending_turn_without_duplicate_user_prompt(
    tmp_path: Path,
) -> None:
    """Codex rollout JSONL flushes pending final turns and echoes user once."""
    output_dir = tmp_path / "jobs"
    output_dir.mkdir()
    task = _make_multistep_task(
        tmp_path,
        [("zebra", "Zebra prompt.\n"), ("alpha", "Alpha prompt.\n")],
    )
    trial = _make_trial(output_dir, task, agent_name="codex")
    job_id = uuid4()
    watcher = TrialWatcher()

    _start_step_dirs(trial, "zebra")
    s1 = trial / "agent" / "sessions" / "2026" / "12" / "26"
    s1.mkdir(parents=True)
    (s1 / "rollout-001.jsonl").write_text(
        "\n".join(
            [
                _codex_event("turn_context", {"model": "gpt-5-mini"}),
                _codex_message("user", "Zebra prompt.\n", ts="t1"),
                _codex_message("assistant", "zebra complete", ts="t2"),
                _codex_token_count(100),
                # Pending final assistant turn with NO trailing token_count!
                _codex_message("assistant", "zebra pending final", ts="t3"),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    watcher.watch_job(output_dir, job_id=job_id, drain=True, raise_on_error=True)

    _archive_step(trial, "zebra")
    _start_step_dirs(trial, "alpha")
    s2 = trial / "agent" / "sessions" / "2026" / "12" / "26"
    s2.mkdir(parents=True)
    (s2 / "rollout-002.jsonl").write_text(
        "\n".join(
            [
                _codex_event("turn_context", {"model": "gpt-5-mini"}),
                _codex_message("user", "Alpha prompt.\n", ts="t4"),
                _codex_message("assistant", "alpha pending final", ts="t5"),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    watcher.watch_job(
        output_dir, job_id=job_id, drain=True, raise_on_error=True, final=True
    )

    summary = [
        (s["source"], s["message"], (s.get("extra") or {}).get("trajectory_name"))
        for s in read_steps(trial)
    ]
    assert summary == [
        ("user", "Zebra prompt.\n", "steps/zebra"),
        ("agent", "zebra complete", "steps/zebra"),
        ("agent", "zebra pending final", "steps/zebra"),
        ("user", "Alpha prompt.\n", "steps/alpha"),
        ("agent", "alpha pending final", "steps/alpha"),
    ]


def test_watcher_restart_and_vm_retry_replay_once_via_relay(tmp_path: Path) -> None:
    """Fresh watcher avoids duplicates; retried VM triggers relay restart cleanly."""
    task = _make_multistep_task(
        tmp_path,
        [("zebra", "Zebra prompt.\n"), ("alpha", "Alpha prompt.\n")],
    )
    job_id = uuid4()
    store = LocalNamedObjectStore(tmp_path / "relay")
    reader = LiveRelayReader(store, job_id=job_id, phase="agent")

    # Attempt 1 on VM 1: publishes zebra, then restarts watcher locally before alpha.
    vm1_out = tmp_path / "vm1"
    vm1_out.mkdir()
    trial1 = _make_trial(vm1_out, task, agent_name="claude-code")
    push1 = LiveRelayPush(store, job_id=job_id, phase="agent")
    _start_step_dirs(trial1, "zebra")
    (trial1 / "agent" / "claude-code.txt").write_text(
        _claude_init("z1")
        + "\n"
        + _claude_tool_turn("c1", "vm1 zebra", "echo 1", "1", finish=True),
        encoding="utf-8",
    )
    TrialWatcher().watch_job(vm1_out, job_id=job_id, drain=True, raise_on_error=True)
    first_steps = _relay_steps(vm1_out, store, push1, reader)
    assert [s["message"] for s in first_steps] == ["Zebra prompt.\n", "vm1 zebra"]
    # Restart watcher on VM 1 with no new bytes -> zero duplicates.
    TrialWatcher().watch_job(vm1_out, job_id=job_id, drain=True, raise_on_error=True)
    assert len(read_steps(trial1)) == 2

    # Attempt 2 on retried VM 2 (empty local .ge-live/, same job_id & relay store).
    vm2_out = tmp_path / "vm2"
    vm2_out.mkdir()
    trial2 = _make_trial(vm2_out, task, agent_name="claude-code")
    push2 = LiveRelayPush(store, job_id=job_id, phase="agent")
    _start_step_dirs(trial2, "zebra")
    (trial2 / "agent" / "claude-code.txt").write_text(
        _claude_init("z2")
        + "\n"
        + _claude_tool_turn("c1", "vm2 zebra", "echo 1", "1", finish=True),
        encoding="utf-8",
    )
    _archive_step(trial2, "zebra")
    _start_step_dirs(trial2, "alpha")
    (trial2 / "agent" / "claude-code.txt").write_text(
        _claude_init("a2")
        + "\n"
        + _claude_tool_turn("c2", "vm2 alpha", "echo 2", "2", finish=True),
        encoding="utf-8",
    )
    TrialWatcher().watch_job(vm2_out, job_id=job_id, drain=True, raise_on_error=True)

    async def _sync_and_read() -> tuple[list[dict[str, Any]], bool]:
        """Push attempt 2 batches and read from viewer sequence 1."""
        await push2.sync(vm2_out)
        # Viewer already saw sequence 1 from attempt 1.
        steps, _seq = await reader.steps("task__trial", after_sequence=1, after_step=2)
        return steps, reader.restarted

    retried_steps, restarted = asyncio.run(_sync_and_read())
    assert restarted is True
    assert [
        (s["step_id"], s["message"], (s.get("extra") or {}).get("trajectory_name"))
        for s in retried_steps
    ] == [
        (1, "Zebra prompt.\n", "steps/zebra"),
        (2, "vm2 zebra", "steps/zebra"),
        (3, "Alpha prompt.\n", "steps/alpha"),
        (4, "vm2 alpha", "steps/alpha"),
    ]


def test_incremental_recovery_avoids_full_steps_scan_and_keeps_prefix_off_steady_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Steady-state polls read O(delta) from steps.jsonl and skip prefix checks."""
    output_dir = tmp_path / "jobs"
    output_dir.mkdir()
    task = _make_multistep_task(
        tmp_path,
        [("zebra", "Zebra prompt.\n"), ("alpha", "Alpha prompt.\n")],
    )
    trial = _make_trial(
        output_dir, task, agent_name="claude-code", resume_trajectory=True
    )
    job_id = uuid4()
    _start_step_dirs(trial, "zebra")
    log = trial / "agent" / "claude-code.txt"
    log.write_text(
        _claude_init("z1")
        + "\n"
        + _claude_tool_turn("c1", "z turn 1", "echo 1", "1", finish=True),
        encoding="utf-8",
    )
    TrialWatcher().watch_job(output_dir, job_id=job_id, drain=True, raise_on_error=True)
    _archive_step(trial, "zebra", preserve_agent=True)
    _start_step_dirs(trial, "alpha")
    with log.open("a", encoding="utf-8") as handle:
        handle.write(_claude_tool_turn("c2", "a turn 1", "echo 2", "2", finish=True))

    # Patch publisher's binding and prove the spy fires on a real transition.
    prefix_calls = 0
    real_prefix = publisher_module.file_has_exact_prefix

    def spy_prefix(*args: Any, **kwargs: Any) -> Any:
        """Count every cumulative prefix check executed by the publisher."""
        nonlocal prefix_calls
        prefix_calls += 1
        return real_prefix(*args, **kwargs)

    monkeypatch.setattr(publisher_module, "file_has_exact_prefix", spy_prefix)
    assert publisher_module.file_has_exact_prefix is spy_prefix

    # Late-style transition check: verify spy detects a real cumulative transition call.
    late_out = tmp_path / "late_spy"
    late_out.mkdir()
    late_trial = _make_trial(
        late_out, task, agent_name="claude-code", resume_trajectory=True
    )
    _start_step_dirs(late_trial, "zebra")
    step1_text = (
        _claude_init("lz")
        + "\n"
        + _claude_tool_turn("c1", "z1", "echo 1", "1", finish=True)
    )
    (late_trial / "steps" / "zebra" / "agent" / "claude-code.txt").write_text(
        step1_text, encoding="utf-8"
    )
    _start_step_dirs(late_trial, "alpha")
    (late_trial / "agent" / "claude-code.txt").write_text(
        step1_text + _claude_tool_turn("c2", "a1", "echo 2", "2", finish=True),
        encoding="utf-8",
    )
    TrialWatcher().watch_job(late_out, job_id=uuid4(), drain=True, raise_on_error=True)
    assert prefix_calls == 1

    # Finish alpha's first turn on the live trial, then reset spy for steady-state.
    TrialWatcher().watch_job(output_dir, job_id=job_id, drain=True, raise_on_error=True)
    prefix_calls = 0

    # Now append one more turn on the already-tracked alpha inode and measure reads!
    steps_path = trial / ".ge-live" / "steps.jsonl"
    steps_size_before = steps_path.stat().st_size
    assert steps_size_before > 0

    step_scan_ranges: list[tuple[int, int, int]] = []
    active_steps_fds: set[int] = set()
    tail_read_depth = 0
    real_control_reader = live_trajectory_module._control_reader
    real_read_control = live_trajectory_module._read_control
    real_read_range = live_trajectory_module._read_range

    @contextmanager
    def spy_control_reader(
        trial_dir: Path, name: str, maximum: int, shared_lock: bool
    ) -> Iterator[tuple[int, os.stat_result]]:
        """Track descriptors opened for `.ge-live/steps.jsonl`."""
        with real_control_reader(trial_dir, name, maximum, shared_lock) as (fd, before):
            if name == "steps.jsonl":
                active_steps_fds.add(fd)
            try:
                yield fd, before
            finally:
                active_steps_fds.discard(fd)

    def spy_read_control(
        trial_dir: Path,
        name: str,
        maximum: int,
        *,
        shared_lock: bool = False,
        last: int | None = None,
    ) -> bytes:
        """Mark bounded `last`-tail control reads so full scans stay distinguishable."""
        nonlocal tail_read_depth
        bounded_tail = name == "steps.jsonl" and last is not None
        if bounded_tail:
            tail_read_depth += 1
        try:
            return real_read_control(
                trial_dir,
                name,
                maximum,
                shared_lock=shared_lock,
                last=last,
            )
        finally:
            if bounded_tail:
                tail_read_depth -= 1

    def spy_read_range(descriptor: int, start: int, end: int) -> bytes:
        """Record every non-tail byte range read from `.ge-live/steps.jsonl`."""
        if descriptor in active_steps_fds and tail_read_depth == 0:
            step_scan_ranges.append((start, end, end - start))
        return real_read_range(descriptor, start, end)

    monkeypatch.setattr(live_trajectory_module, "_control_reader", spy_control_reader)
    monkeypatch.setattr(live_trajectory_module, "_read_control", spy_read_control)
    monkeypatch.setattr(live_trajectory_module, "_read_range", spy_read_range)

    with log.open("a", encoding="utf-8") as handle:
        handle.write(_claude_tool_turn("c3", "a turn 2", "echo 3", "3", finish=True))
    # Restarted watcher must not full-scan steps.jsonl or run prefix checks.
    TrialWatcher().watch_job(output_dir, job_id=job_id, drain=True, raise_on_error=True)

    assert all(start > 0 for start, _, _ in step_scan_ranges)
    assert sum(nbytes for _, _, nbytes in step_scan_ranges) < steps_size_before
    assert prefix_calls == 0
    assert [s["message"] for s in read_steps(trial)] == [
        "Zebra prompt.\n",
        "z turn 1",
        "Alpha prompt.\n",
        "a turn 1",
        "a turn 2",
    ]

    # Deleting local step-state.json recovers cleanly from steps.jsonl with 0 dupes.
    state_file = trial / ".ge-live" / "step-state.json"
    if state_file.exists():
        state_file.unlink()
    step_scan_ranges.clear()
    with log.open("a", encoding="utf-8") as handle:
        handle.write(_claude_tool_turn("c4", "a turn 3", "echo 4", "4", finish=True))
    TrialWatcher().watch_job(output_dir, job_id=job_id, drain=True, raise_on_error=True)
    # Deleting step-state.json proves the _read_range spy sees a real full-file rebuild.
    assert any(
        start == 0 and nbytes >= steps_size_before
        for start, _, nbytes in step_scan_ranges
    )
    assert [s["message"] for s in read_steps(trial)] == [
        "Zebra prompt.\n",
        "z turn 1",
        "Alpha prompt.\n",
        "a turn 1",
        "a turn 2",
        "a turn 3",
    ]


@pytest.mark.parametrize(
    "link_rel",
    [
        "steps",
        "steps/zebra",
        "steps/zebra/agent",
        "steps/zebra/verifier",
        "steps/zebra/agent/claude-code.txt",
    ],
)
def test_multistep_confinement_refuses_symlinks_and_seals_terminal(
    tmp_path: Path, link_rel: str
) -> None:
    """Symlinked step paths degrade; 0644 files and terminal seal keep working."""
    task = _make_multistep_task(
        tmp_path,
        [("zebra", "Zebra prompt.\n"), ("alpha", "Alpha prompt.\n")],
    )
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("do not read\n", encoding="utf-8")

    bad_out = tmp_path / "bad"
    bad_out.mkdir()
    bad_trial = _make_trial(bad_out, task, agent_name="claude-code")
    target = bad_trial / link_rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.symlink_to(outside / "secret.txt" if link_rel.endswith(".txt") else outside)

    meta = LiveTrialPublisher().publish(
        bad_trial, job_id=uuid4(), agent_name="claude-code", task_dir=task
    )
    assert meta.state is LiveStreamState.DEGRADED
    assert read_steps(bad_trial) == []

    # Clean multi-step trial with 0644 files seals terminal COMPLETE cleanly.
    ok_out = tmp_path / "ok"
    ok_out.mkdir()
    ok_trial = _make_trial(ok_out, task, agent_name="claude-code")
    _start_step_dirs(ok_trial, "zebra")
    log = ok_trial / "agent" / "claude-code.txt"
    log.write_text(
        _claude_init("z1")
        + "\n"
        + _claude_tool_turn("c1", "zebra ok", "echo ok", "ok"),
        encoding="utf-8",
    )
    os.chmod(log, 0o644)
    job_id = uuid4()
    trial_id = uuid4()
    watcher = TrialWatcher()
    sealed = watcher.reconcile_job(
        ok_out,
        job_id=job_id,
        trial_ids={ok_trial.name: trial_id},
        state=LiveStreamState.COMPLETE,
    )
    assert len(sealed) == 1
    assert sealed[0].state is LiveStreamState.COMPLETE
    assert sealed[0].trial_id == trial_id
    assert [s["message"] for s in read_steps(ok_trial)] == [
        "Zebra prompt.\n",
        "zebra ok",
    ]
    assert read_meta(ok_trial) is not None
    assert not (ok_trial / ".ge-live" / "step-state.json").exists()


def test_inspect_trial_steps_allows_declared_steps_past_native_entry_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`inspect_trial_steps` imposes no MAX_NATIVE_ENTRIES cap on `trial/steps/`."""
    monkeypatch.setattr(native_tail_module, "MAX_NATIVE_ENTRIES", 2)
    declared = ("s1", "s2", "s3", "s4")
    trial = tmp_path / "task__trial"
    for name in declared:
        _start_step_dirs(trial, name)
        (trial / "steps" / name / "agent" / "a.txt").write_text("ok", encoding="utf-8")

    state = native_tail_module.inspect_trial_steps(trial, declared)

    assert state.existing == frozenset(declared)
    assert state.archived_agent == frozenset(declared)
    assert state.has_undeclared is False


def test_drain_completes_all_declared_step_archives_past_base_poll_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`drain()` consumes all bounded chunks across archived steps until exhausted."""
    monkeypatch.setattr(native_tail_module, "MAX_RAW_BYTES_PER_POLL", 16)
    output_dir = tmp_path / "jobs"
    output_dir.mkdir()
    declared = [(f"step-{i}", f"Prompt {i}.\n") for i in range(4)]
    task = _make_multistep_task(tmp_path, declared, live_log="agent/team.log")
    trial = _make_trial(output_dir, task, agent_name="team-harness")
    for i, (name, _) in enumerate(declared):
        _start_step_dirs(trial, name)
        (trial / "steps" / name / "agent" / "team.log").write_text(
            f"10:00:0{i}  lead  step {i}\n", encoding="utf-8"
        )
        (trial / "steps" / name / "verifier" / "test-stdout.txt").write_text(
            f"v{i}\n", encoding="utf-8"
        )

    job_id = uuid4()
    sealed = TrialWatcher().reconcile_job(
        output_dir,
        job_id=job_id,
        trial_ids={trial.name: uuid4()},
        state=LiveStreamState.COMPLETE,
    )

    assert len(sealed) == 1
    assert sealed[0].state is LiveStreamState.COMPLETE
    steps = read_steps(trial)
    agent_msgs = [s["message"] for s in steps if s["source"] == "agent"]
    verifier_msgs = [
        s["message"]
        for s in steps
        if s["source"] == "system" and s["message"] != "Verifier started."
    ]
    assert "".join(agent_msgs) == "".join(
        f"10:00:0{i}  lead  step {i}\n" for i in range(4)
    )
    assert verifier_msgs == [f"v{i}\n" for i in range(4)]


@pytest.mark.parametrize("early", [False, True])
@pytest.mark.parametrize("mode", ["append", "replace"])
@pytest.mark.parametrize("repeat_count", [1, 1000], ids=["short", "long"])
def test_preserved_raw_log_append_and_replace_across_early_late_and_restart(
    tmp_path: Path, early: bool, mode: str, repeat_count: int
) -> None:
    """Copied archive with appended or replaced root loses no tail and no dupes."""
    output_dir = tmp_path / "jobs"
    output_dir.mkdir()
    task = _make_multistep_task(
        tmp_path,
        [("zebra", "Zebra.\n"), ("alpha", "Alpha.\n")],
        live_log="agent/team.log",
    )
    trial = _make_trial(
        output_dir, task, agent_name="team-harness", resume_trajectory=True
    )
    job_id = uuid4()
    _start_step_dirs(trial, "zebra")
    log = trial / "agent" / "team.log"
    log.write_text("first line\n" * repeat_count + "start of partial", encoding="utf-8")
    if early:
        TrialWatcher().watch_job(
            output_dir, job_id=job_id, drain=True, raise_on_error=True
        )

    _archive_step(trial, "zebra", preserve_agent=True)
    _start_step_dirs(trial, "alpha")
    if mode == "append":
        with log.open("a", encoding="utf-8") as handle:
            handle.write(" continued\nsecond line\n")
    else:
        log.rename(log.with_suffix(".held"))
        log.write_text(
            "different new file at another step\n" * repeat_count + "second line\n",
            encoding="utf-8",
        )

    TrialWatcher().watch_job(
        output_dir, job_id=job_id, drain=True, raise_on_error=True, final=True
    )
    # Restart watcher and delete step-state.json to prove no replay on tick 3.
    state_file = trial / ".ge-live" / "step-state.json"
    if state_file.exists():
        state_file.unlink()
    TrialWatcher().watch_job(
        output_dir, job_id=job_id, drain=True, raise_on_error=True, final=True
    )

    msg = "".join(s["message"] for s in read_steps(trial) if s["source"] == "agent")
    assert msg.count("first line\n") == repeat_count
    assert msg.count("start of partial") == 1
    assert msg.count(" continued\n") == (1 if mode == "append" else 0)
    assert msg.count("second line\n") == 1


def test_late_start_cumulative_raw_log_holds_and_scrubs_split_secret(
    tmp_path: Path,
) -> None:
    """Late watcher on cumulative raw log scrubs a secret split across step 1 and 2."""
    output_dir = tmp_path / "jobs"
    output_dir.mkdir()
    task = _make_multistep_task(
        tmp_path,
        [("zebra", "Zebra.\n"), ("alpha", "Alpha.\n")],
        live_log="agent/team.log",
    )
    trial = _make_trial(
        output_dir, task, agent_name="team-harness", resume_trajectory=True
    )
    cut = 12
    _start_step_dirs(trial, "zebra")
    log = trial / "agent" / "team.log"
    log.write_text(f"10:00:01  lead  {SECRET[:cut]}", encoding="utf-8")
    _archive_step(trial, "zebra", preserve_agent=True)
    _start_step_dirs(trial, "alpha")
    with log.open("a", encoding="utf-8") as handle:
        handle.write(f"{SECRET[cut:]} done\n")

    TrialWatcher().watch_job(
        output_dir,
        job_id=uuid4(),
        scrub=Scrubber([SECRET]),
        drain=True,
        raise_on_error=True,
        final=True,
    )
    agent_text = "".join(
        s["message"] for s in read_steps(trial) if s["source"] == "agent"
    )
    assert SECRET[:cut] not in agent_text
    assert SECRET not in agent_text
    assert "10:00:01  lead  [redacted" in agent_text
    assert agent_text.endswith(" done\n")


INERT_SPLIT_TOKEN = "demo_inert_fixture_token_0123456789"


def test_drain_completes_multi_step_multi_chunk_inputs_past_fixed_poll_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Progress-driven drain reads all bounded chunks across steps without spinning."""
    monkeypatch.setattr(native_tail_module, "MAX_RAW_BYTES_PER_POLL", 64)
    output_dir = tmp_path / "jobs"
    output_dir.mkdir()
    seq = ["frost", "dawn", "ash"]
    task = _make_multistep_task(
        tmp_path, [(name, f"{name} text\n") for name in seq], live_log="agent/team.log"
    )
    trial = _make_trial(output_dir, task, agent_name="team-harness")
    expected: list[str] = []
    for idx, name in enumerate(seq):
        _start_step_dirs(trial, name)
        # 1000 lines (~15 KB) per step -> ~704 chunks > old 521 fixed poll bound.
        data = "".join(f"{idx} {j:04d} delta\n" for j in range(1000))
        (trial / "steps" / name / "agent" / "team.log").write_text(
            data, encoding="utf-8"
        )
        expected.append(data)
    pub = LiveTrialPublisher()
    jid = uuid4()
    pub.drain(trial, job_id=jid, agent_name="team-harness", task_dir=task, final=True)
    assert trial not in pub._retry_trials
    msg = "".join(s["message"] for s in read_steps(trial) if s["source"] == "agent")
    assert msg == "".join(expected)

    # Immutable end-of-input control: a second drain does zero extra publishes.
    pub_calls = 0
    orig_pub = pub.publish

    def count_publish(*args: Any, **kwargs: Any) -> Any:
        """Count drain publish calls on settled input."""
        nonlocal pub_calls
        pub_calls += 1
        return orig_pub(*args, **kwargs)

    monkeypatch.setattr(pub, "publish", count_publish)
    pub.drain(trial, job_id=jid, agent_name="team-harness", task_dir=task, final=True)
    assert pub_calls == 1


def test_drain_counts_real_input_progress_before_durable_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A single large structured turn spanning many chunks drains to completion."""
    monkeypatch.setattr(native_tail_module, "MAX_RAW_BYTES_PER_POLL", 64)
    output_dir = tmp_path / "jobs"
    output_dir.mkdir()
    task = _make_multistep_task(tmp_path, [("zebra", "Z.\n"), ("alpha", "A.\n")])
    trial = _make_trial(output_dir, task, agent_name="claude-code")
    _start_step_dirs(trial, "zebra")
    # 550 ignored progress chunks (> old 519 bound) before the turn closes.
    noise = "".join(
        json.dumps({"type": "ignored_progress", "idx": i, "pad": "x" * 60}) + "\n"
        for i in range(420)
    )
    body = (
        _claude_init("s1")
        + "\n"
        + noise
        + _claude_tool_turn("c1", "BIG_TURN_DONE", "echo ok", "ok", finish=True)
    )
    (trial / "steps" / "zebra" / "agent" / "claude-code.txt").write_text(
        body, encoding="utf-8"
    )
    pub = LiveTrialPublisher()
    pub.drain(
        trial, job_id=uuid4(), agent_name="claude-code", task_dir=task, final=True
    )
    assert trial not in pub._retry_trials
    assert any("BIG_TURN_DONE" in s["message"] for s in read_steps(trial))


def _codex_exec_msg(text: str) -> str:
    """One Codex exec JSONL agent_message line as written to `agent/codex.txt`."""
    return (
        json.dumps(
            {
                "type": "item.completed",
                "item": {"id": "item_1", "type": "agent_message", "text": text},
            },
            separators=(",", ":"),
        )
        + "\n"
    )


def test_codex_step_preserves_raw_fallback_when_sessions_appear_then_resets_next_step(
    tmp_path: Path,
) -> None:
    """Codex stays on exec fallback for one step and archive, then resets on step 2."""
    output_dir = tmp_path / "jobs"
    output_dir.mkdir()
    task = _make_multistep_task(tmp_path, [("zebra", "Z.\n"), ("alpha", "A.\n")])
    trial = _make_trial(output_dir, task, agent_name="codex")
    job_id = uuid4()
    _start_step_dirs(trial, "zebra")
    raw = trial / "agent" / "codex.txt"
    raw.write_text(_codex_exec_msg("zebra raw 1"), encoding="utf-8")
    pub = LiveTrialPublisher()
    pub.publish(trial, job_id=job_id, agent_name="codex", task_dir=task)

    # Sessions file appears mid-step while raw fallback also grows.
    sess_dir = trial / "agent" / "sessions"
    sess_dir.mkdir(parents=True)
    (sess_dir / "rollout-z.jsonl").write_text(
        "\n".join(
            [
                _codex_message("assistant", "zebra session duplicate"),
                _codex_token_count(1),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    with raw.open("a", encoding="utf-8") as handle:
        handle.write(_codex_exec_msg("zebra raw 2"))
    pub.publish(trial, job_id=job_id, agent_name="codex", task_dir=task)

    # Archiving zebra keeps exec fallback; step 2 chooses sessions fresh.
    _archive_step(trial, "zebra")
    with (trial / "steps" / "zebra" / "agent" / "codex.txt").open(
        "a", encoding="utf-8"
    ) as handle:
        handle.write(_codex_exec_msg("zebra raw 3"))
    _start_step_dirs(trial, "alpha")
    alpha_sess = trial / "agent" / "sessions"
    alpha_sess.mkdir(parents=True)
    (alpha_sess / "rollout-a.jsonl").write_text(
        "\n".join(
            [
                _codex_message("assistant", "alpha from session"),
                _codex_token_count(2),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    pub.drain(trial, job_id=job_id, agent_name="codex", task_dir=task, final=True)

    steps = read_steps(trial)
    z_msgs = [
        s["message"]
        for s in steps
        if s.get("extra", {}).get("trajectory_name") == "steps/zebra"
        and s["source"] == "agent"
    ]
    a_msgs = [
        s["message"]
        for s in steps
        if s.get("extra", {}).get("trajectory_name") == "steps/alpha"
        and s["source"] == "agent"
    ]
    assert z_msgs == ["zebra raw 1", "zebra raw 2", "zebra raw 3"]
    assert "zebra session duplicate" not in "".join(z_msgs)
    assert any("alpha from session" in m for m in a_msgs)


def test_combined_log_held_secret_suffix_allows_verifier_progress_without_flushing(
    tmp_path: Path,
) -> None:
    """Held secret suffix in combined live_log never blocks root/archived verifiers."""
    output_dir = tmp_path / "jobs"
    output_dir.mkdir()
    task = _make_multistep_task(
        tmp_path, [("zebra", "Z.\n"), ("alpha", "A.\n")], live_log="live/combined.log"
    )
    trial = _make_trial(output_dir, task, agent_name="team-harness")
    job_id = uuid4()
    token = INERT_SPLIT_TOKEN
    scrub = Scrubber([token])
    cut = 14
    _start_step_dirs(trial, "zebra")
    combined = trial / "live" / "combined.log"
    combined.parent.mkdir(parents=True)
    combined.write_text(f"hello\n{token[:cut]}", encoding="utf-8")
    (trial / "verifier" / "test-stdout.txt").write_text(
        "root verifier ok\n", encoding="utf-8"
    )
    pub = LiveTrialPublisher()
    pub.drain(
        trial,
        job_id=job_id,
        agent_name="team-harness",
        scrub=scrub,
        task_dir=task,
        final=False,
    )
    assert trial not in pub._retry_trials
    before_text = "".join(s["message"] for s in read_steps(trial))
    assert "root verifier ok\n" in before_text
    assert token[:cut] not in before_text

    # Archiving zebra verifier and completing token in combined.log scrubs whole token.
    _archive_step(trial, "zebra")
    _start_step_dirs(trial, "alpha")
    (trial / "verifier" / "test-stdout.txt").write_text(
        "alpha verifier ok\n", encoding="utf-8"
    )
    with combined.open("a", encoding="utf-8") as handle:
        handle.write(f"{token[cut:]}\nafter\n")
    pub.drain(
        trial,
        job_id=job_id,
        agent_name="team-harness",
        scrub=scrub,
        task_dir=task,
        final=True,
    )
    all_text = "".join(s["message"] for s in read_steps(trial))
    assert token[:cut] not in all_text
    assert token not in all_text
    assert "alpha verifier ok\n" in all_text
    assert "[redacted" in all_text and "after\n" in all_text


@pytest.mark.parametrize(
    ("chunks", "restart_after_first"),
    [
        ([f"ok\n{INERT_SPLIT_TOKEN[:14]}", f"{INERT_SPLIT_TOKEN[14:]}\ndone\n"], False),
        ([f"ok\n{INERT_SPLIT_TOKEN[:14]}", f"{INERT_SPLIT_TOKEN[14:]}\ndone\n"], True),
        (
            [
                INERT_SPLIT_TOKEN[:10],
                INERT_SPLIT_TOKEN[10:20],
                f"{INERT_SPLIT_TOKEN[20:]}\nend\n",
            ],
            False,
        ),
        ([INERT_SPLIT_TOKEN[:14], INERT_SPLIT_TOKEN[14:]], False),
    ],
    ids=["two-step", "two-step-restart", "three-step", "two-step-eof"],
)
def test_cross_step_verifier_split_secret_is_scrubbed_without_raw_carry_on_disk(
    tmp_path: Path, chunks: list[str], restart_after_first: bool
) -> None:
    """Inert token split across archived step verifiers never leaks or persists raw."""
    output_dir = tmp_path / "jobs"
    output_dir.mkdir()
    names = [f"s{i}" for i in range(len(chunks))]
    task = _make_multistep_task(tmp_path, [(n, f"{n}.\n") for n in names])
    trial = _make_trial(output_dir, task, agent_name="plain")
    job_id = uuid4()
    token = INERT_SPLIT_TOKEN
    scrub = Scrubber([token])

    _start_step_dirs(trial, names[0])
    (trial / "steps" / names[0] / "verifier" / "test-stdout.txt").write_text(
        chunks[0], encoding="utf-8"
    )
    LiveTrialPublisher().drain(
        trial, job_id=job_id, agent_name="plain", scrub=scrub, task_dir=task
    )
    state_path = trial / ".ge-live" / "step-state.json"
    if state_path.exists():
        raw_state = state_path.read_text(encoding="utf-8")
        assert token[:10] not in raw_state
        if restart_after_first:
            state_path.unlink()

    for name, text in zip(names[1:], chunks[1:], strict=True):
        _start_step_dirs(trial, name)
        (trial / "steps" / name / "verifier" / "test-stdout.txt").write_text(
            text, encoding="utf-8"
        )
    LiveTrialPublisher().drain(
        trial,
        job_id=job_id,
        agent_name="plain",
        scrub=scrub,
        task_dir=task,
        final=True,
    )
    verifier_text = "".join(
        s["message"]
        for s in read_steps(trial)
        if s["source"] == "system" and s["message"] != "Verifier started."
    )
    assert token not in verifier_text
    assert token[:10] not in verifier_text
    assert "[redacted" in verifier_text


def test_innocent_held_verifier_prefix_stays_with_its_original_step(
    tmp_path: Path,
) -> None:
    """An innocent held verifier prefix followed by unrelated text keeps its step."""
    output_dir = tmp_path / "jobs"
    output_dir.mkdir()
    task = _make_multistep_task(tmp_path, [("s0", "S0.\n"), ("s1", "S1.\n")])
    trial = _make_trial(output_dir, task, agent_name="plain")
    job_id = uuid4()
    scrub = Scrubber([INERT_SPLIT_TOKEN])
    prefix = INERT_SPLIT_TOKEN[:10]

    _start_step_dirs(trial, "s0")
    (trial / "steps" / "s0" / "verifier" / "test-stdout.txt").write_text(
        f"ok\n{prefix}", encoding="utf-8"
    )
    LiveTrialPublisher().drain(
        trial, job_id=job_id, agent_name="plain", scrub=scrub, task_dir=task
    )
    _start_step_dirs(trial, "s1")
    (trial / "steps" / "s1" / "verifier" / "test-stdout.txt").write_text(
        "unrelated text\n", encoding="utf-8"
    )
    LiveTrialPublisher().drain(
        trial,
        job_id=job_id,
        agent_name="plain",
        scrub=scrub,
        task_dir=task,
        final=True,
    )
    by_step: dict[str, str] = {"steps/s0": "", "steps/s1": ""}
    for s in read_steps(trial):
        if s["source"] == "system" and s["message"] != "Verifier started.":
            traj = s.get("extra", {}).get("trajectory_name")
            if traj in by_step:
                by_step[traj] += s["message"]
    assert by_step["steps/s0"] == f"ok\n{prefix}"
    assert by_step["steps/s1"] == "unrelated text\n"


def test_cross_step_verifier_carry_preserves_multibyte_utf8_across_slice_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Multibyte UTF-8 split across `read_source_slice` keeps exact byte offsets."""
    monkeypatch.setattr(native_tail_module, "MAX_RAW_BYTES_PER_POLL", 16)
    output_dir = tmp_path / "jobs"
    output_dir.mkdir()
    task = _make_multistep_task(tmp_path, [("s0", "S0.\n"), ("s1", "S1.\n")])
    trial = _make_trial(output_dir, task, agent_name="plain")
    job_id = uuid4()
    token = INERT_SPLIT_TOKEN
    scrub = Scrubber([token])
    # Slice boundary at 16 bytes cuts inside the 4-byte emoji after the token tail.
    s1_body = f"{token[22:]}  {'🚀' * 6}\nend\n"

    _start_step_dirs(trial, "s0")
    (trial / "steps" / "s0" / "verifier" / "test-stdout.txt").write_text(
        token[:22], encoding="utf-8"
    )
    _start_step_dirs(trial, "s1")
    (trial / "steps" / "s1" / "verifier" / "test-stdout.txt").write_text(
        s1_body, encoding="utf-8"
    )
    meta = LiveTrialPublisher().drain(
        trial,
        job_id=job_id,
        agent_name="plain",
        scrub=scrub,
        task_dir=task,
        final=True,
    )
    assert meta.state is LiveStreamState.RUNNING
    text = "".join(
        s["message"]
        for s in read_steps(trial)
        if s["source"] == "system" and s["message"] != "Verifier started."
    )
    assert token not in text
    assert "\ufffd" not in text
    assert f"{'🚀' * 6}\nend\n" in text


def test_frontier_skips_completed_steps_on_steady_state_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Steady-state publish on active step probes only the frontier, not done steps."""
    output_dir = tmp_path / "jobs"
    output_dir.mkdir()
    names = [f"step_{i:02d}" for i in range(10)]
    task = _make_multistep_task(tmp_path, [(n, f"{n}.\n") for n in names])
    trial = _make_trial(output_dir, task, agent_name="plain")
    job_id = uuid4()
    pub = LiveTrialPublisher()
    for name in names[:-1]:
        _start_step_dirs(trial, name)
        (trial / "agent" / "plain.txt").write_text(f"{name} a\n", encoding="utf-8")
        (trial / "verifier" / "test-stdout.txt").write_text(
            f"{name} v\n", encoding="utf-8"
        )
        _archive_step(trial, name)
    _start_step_dirs(trial, names[-1])
    (trial / "agent" / "plain.txt").write_text("active 0\n", encoding="utf-8")
    pub.drain(trial, job_id=job_id, agent_name="plain", task_dir=task)

    probed_steps: list[str | None] = []
    real_probe = publisher_module.probe_source

    def spy_probe(*args: Any, **kwargs: Any) -> Any:
        """Record which step names are probed during steady-state append."""
        probed_steps.append(kwargs.get("step_name"))
        return real_probe(*args, **kwargs)

    monkeypatch.setattr(publisher_module, "probe_source", spy_probe)
    with (trial / "agent" / "plain.txt").open("a", encoding="utf-8") as handle:
        handle.write("active 1\n")
    pub.publish(trial, job_id=job_id, agent_name="plain", task_dir=task)
    assert not any(step in names[:-1] for step in probed_steps)
    assert any("active 1\n" in s["message"] for s in read_steps(trial))


@pytest.mark.parametrize("mode", ["final_same", "final_restarted", "live_verifier"])
def test_single_step_codex_pending_final_and_verifier_transition(
    tmp_path: Path, mode: str
) -> None:
    """Single-step Codex flushes a pending final turn and transitions to verifier."""
    output_dir = tmp_path / "jobs"
    output_dir.mkdir()
    task = tmp_path / "single_task"
    task.mkdir()
    (task / "task.toml").write_text('version = "1.0"\n', encoding="utf-8")
    (task / "instruction.md").write_text("Single step prompt.\n", encoding="utf-8")
    trial = _make_trial(output_dir, task, agent_name="codex")
    job_id = uuid4()

    sessions = trial / "agent" / "sessions" / "2026" / "12" / "26"
    sessions.mkdir(parents=True)
    (sessions / "rollout-single.jsonl").write_text(
        "\n".join(
            [
                _codex_event("turn_context", {"model": "gpt-5-mini"}, ts="t1"),
                _codex_message("user", "Single step prompt.\n", ts="t1"),
                _codex_message("assistant", "single complete", ts="t2"),
                _codex_token_count(50),
                _codex_message("assistant", "single pending final", ts="t3"),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    watcher = TrialWatcher()
    watcher.watch_job(output_dir, job_id=job_id, drain=True, raise_on_error=True)
    assert [(s["source"], s["message"]) for s in read_steps(trial)] == [
        ("user", "Single step prompt.\n"),
        ("agent", "single complete"),
    ]

    (trial / "verifier" / "test-stdout.txt").write_text(
        "single ver ok\n", encoding="utf-8"
    )
    next_watcher = TrialWatcher() if mode == "final_restarted" else watcher
    next_watcher.watch_job(
        output_dir,
        job_id=job_id,
        drain=True,
        raise_on_error=True,
        final=(mode != "live_verifier"),
    )
    assert [
        (s["source"], s["message"], (s.get("extra") or {}).get("trajectory_name"))
        for s in read_steps(trial)
    ] == [
        ("user", "Single step prompt.\n", None),
        ("agent", "single complete", None),
        ("agent", "single pending final", None),
        ("system", "Verifier started.", None),
        ("system", "single ver ok\n", None),
    ]


def test_archive_only_multistep_publisher_discovers_codex_and_verifier(
    tmp_path: Path,
) -> None:
    """Multi-step publisher discovers archived-only Codex sessions and verifiers."""
    output_dir = tmp_path / "jobs"
    output_dir.mkdir()
    task = _make_multistep_task(
        tmp_path, [("draft", "Draft prompt.\n"), ("review", "Review prompt.\n")]
    )
    trial = _make_trial(output_dir, task, agent_name="codex")
    job_id = uuid4()

    archive = trial / "steps" / "draft"
    (archive / "agent" / "sessions").mkdir(parents=True)
    (archive / "verifier").mkdir(parents=True)
    (archive / "agent" / "sessions" / "one.jsonl").write_text(
        _codex_message("user", "prompt") + "\n" + _codex_message("assistant", "reply"),
        encoding="utf-8",
    )
    (archive / "verifier" / "test-stdout.txt").write_text("score\n", encoding="utf-8")

    meta = LiveTrialPublisher().drain(
        trial, job_id=job_id, agent_name="codex", task_dir=task
    )
    assert meta.state is LiveStreamState.RUNNING
    assert [
        (s["source"], s["message"], (s.get("extra") or {}).get("trajectory_name"))
        for s in read_steps(trial)
    ] == [
        ("user", "prompt", "steps/draft"),
        ("agent", "reply", "steps/draft"),
        ("system", "Verifier started.", "steps/draft"),
        ("system", "score\n", "steps/draft"),
    ]


@pytest.mark.parametrize("restarted", [False, True])
def test_root_codex_session_moved_to_steps_draft_resumes_next_record(
    tmp_path: Path, restarted: bool
) -> None:
    """Moving a root Codex rollout into steps/draft resumes at the prior offset."""
    output_dir = tmp_path / "jobs"
    output_dir.mkdir()
    task = _make_multistep_task(
        tmp_path, [("draft", "Draft prompt.\n"), ("review", "Review prompt.\n")]
    )
    trial = _make_trial(output_dir, task, agent_name="codex")
    job_id = uuid4()

    _start_step_dirs(trial, "draft")
    sessions = trial / "agent" / "sessions"
    sessions.mkdir(parents=True)
    rollout = sessions / "rollout.jsonl"
    first_record = _codex_message("user", "request") + "\n"
    second_record = _codex_message("assistant", "answer")
    rollout.write_text(first_record + second_record, encoding="utf-8")

    publisher = LiveTrialPublisher()
    publisher.drain(trial, job_id=job_id, agent_name="codex", task_dir=task)
    first_batch = read_latest_step_batch(trial)
    assert first_batch is not None
    assert first_batch.cursor.source == "agent/sessions/rollout.jsonl"
    assert first_batch.cursor.offset == len(first_record.encode("utf-8"))
    _, offset_before_move = read_step_records(trial, after_offset=0)
    assert [
        (s["source"], s["message"], (s.get("extra") or {}).get("trajectory_name"))
        for s in read_steps(trial)
    ] == [("user", "request", "steps/draft")]

    # Harbor moves root agent/ into steps/draft/agent/ preserving inode identity.
    (trial / "steps" / "draft" / "agent").rmdir()
    (trial / "agent").rename(trial / "steps" / "draft" / "agent")
    moved = trial / "steps" / "draft" / "agent" / "sessions" / "rollout.jsonl"

    next_publisher = LiveTrialPublisher() if restarted else publisher
    next_publisher.drain(trial, job_id=job_id, agent_name="codex", task_dir=task)
    delta_records, offset_after_move = read_step_records(
        trial, after_offset=offset_before_move
    )
    assert len(delta_records) == 1
    delta_payload = json.loads(delta_records[0])
    assert [s["message"] for s in delta_payload["steps"]] == ["answer"]
    final_batch = read_latest_step_batch(trial)
    assert final_batch is not None
    assert final_batch.cursor.source == "steps/draft/agent/sessions/rollout.jsonl"
    assert final_batch.cursor.offset == moved.stat().st_size
    assert final_batch.cursor.event_count == 2
    assert [
        (s["source"], s["message"], (s.get("extra") or {}).get("trajectory_name"))
        for s in read_steps(trial)
    ] == [
        ("user", "request", "steps/draft"),
        ("agent", "answer", "steps/draft"),
    ]
    # Re-draining at EOF emits no duplicate records.
    next_publisher.drain(trial, job_id=job_id, agent_name="codex", task_dir=task)
    assert read_step_records(trial, after_offset=offset_after_move) == (
        [],
        offset_after_move,
    )
