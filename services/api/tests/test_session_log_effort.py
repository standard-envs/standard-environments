"""The level a CLI's own session log states is read from its registry row."""

from __future__ import annotations

import json

import pytest

from ge_api.services import results


def _trial(tmp_path, harness, session_path, lines):
    """One retained trial: its ATIF agent identity and one session log of JSON lines."""
    agent = tmp_path / "agent"
    agent.mkdir(parents=True, exist_ok=True)
    (agent / "trajectory.json").write_text(json.dumps({"agent": {"name": harness}}))
    log = agent / session_path
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("\n".join(json.dumps(line) for line in lines) + "\n")


def _claude(effort=None, per_turn=None, sent=None):
    """Claude Code session lines as 2.1.309 writes them (trials b23ab15f, 86d7b362)."""
    assistant = {"type": "assistant", "message": {"role": "assistant"}}
    if effort is not None:
        assistant["effort"] = effort
    if per_turn is not None:
        assistant["perTurnEffort"] = per_turn
    request = {"type": "api-request", "params": {"output_config": {"effort": sent}}}
    return [assistant] + ([request] if sent is not None else [])


CLAUDE_LOG = "sessions/projects/-app/e85b428f-958b-4f06-8e9d-d535bfea8f92.jsonl"


def test_claude_code_session_states_the_default_level(tmp_path):
    """Default Haiku 5.5 on 2.1.309 ran at medium, and only its log says so."""
    _trial(tmp_path, "claude-code", CLAUDE_LOG, _claude("medium", "medium", "medium"))
    assert results.collect_reasoning_efforts(tmp_path) == ("medium",)


def test_older_claude_code_states_its_level_on_the_assistant_entry(tmp_path):
    """Sonnet 4.6 on 2.1.263 (trial c80517f5) writes only `effort`."""
    _trial(tmp_path, "claude-code", CLAUDE_LOG, _claude(effort="high"))
    assert results.collect_reasoning_efforts(tmp_path) == ("high",)


def test_null_per_turn_effort_states_no_level(tmp_path):
    """Mistral through Claude Code (trial 04117b8e) writes `perTurnEffort: null`."""
    _trial(
        tmp_path,
        "claude-code",
        CLAUDE_LOG,
        [{"type": "assistant", "perTurnEffort": None}],
    )
    assert results.collect_reasoning_efforts(tmp_path) == ()


def test_a_level_outside_the_vocabulary_is_not_kept(tmp_path):
    """Only a known level is kept, as for an ATIF effort."""
    _trial(tmp_path, "claude-code", CLAUDE_LOG, _claude(per_turn="private-value"))
    assert results.collect_reasoning_efforts(tmp_path) == ()


def test_the_first_field_that_states_a_level_decides_the_trial(tmp_path):
    """Two fields that disagree cannot make a false Mixed: the request's field wins."""
    _trial(tmp_path, "claude-code", CLAUDE_LOG, _claude("high", "high", "medium"))
    assert results.collect_reasoning_efforts(tmp_path) == ("medium",)


def test_one_field_that_changes_between_turns_keeps_both_levels(tmp_path):
    """A real change of level during a run is still two levels."""
    lines = _claude(sent="low") + _claude(sent="high")
    _trial(tmp_path, "claude-code", CLAUDE_LOG, lines)
    assert results.collect_reasoning_efforts(tmp_path) == ("high", "low")


def test_subagent_logs_are_read_with_the_main_log(tmp_path):
    """Trial f188c8e3 kept a main log and two subagent logs, all at medium."""
    _trial(tmp_path, "claude-code", CLAUDE_LOG, _claude("medium", "medium", "medium"))
    nested = (
        tmp_path
        / "agent/sessions/projects/-app/d0cfb6df/subagents/agent-a05bf9f0.jsonl"
    )
    nested.parent.mkdir(parents=True)
    nested.write_text(json.dumps(_claude(per_turn="medium")[0]) + "\n")
    assert results.collect_reasoning_efforts(tmp_path) == ("medium",)


def test_codex_default_turn_context_states_no_level(tmp_path):
    """A default Codex run (trial 336d0dff) writes a null setting and no `effort`."""
    context = {
        "type": "turn_context",
        "payload": {"collaboration_mode": {"settings": {"reasoning_effort": None}}},
    }
    _trial(tmp_path, "codex", "sessions/2026/11/09/rollout-1.jsonl", [context])
    assert results.collect_reasoning_efforts(tmp_path) == ()


def test_codex_explicit_effort_is_read_from_its_registry_field(tmp_path):
    """The Codex branch is now a registry row and reads what it always read."""
    context = {"type": "turn_context", "payload": {"effort": "xhigh"}}
    _trial(tmp_path, "codex", "sessions/2026/11/09/rollout-1.jsonl", [context])
    assert results.collect_reasoning_efforts(tmp_path) == ("xhigh",)


def test_grok_build_session_states_its_level(tmp_path):
    """Grok Build (trial 22b8c872) writes `reasoning_effort` on assistant lines."""
    lines = [
        {"type": "system", "content": "You are an agent."},
        {"type": "assistant", "reasoning_effort": "high"},
    ]
    session = "sessions/%2Fapp/883fde49/chat_history.jsonl"
    _trial(tmp_path, "grok-build", session, lines)
    assert results.collect_reasoning_efforts(tmp_path) == ("high",)


@pytest.mark.parametrize("harness", ["opencode", "pi", "antigravity-cli"])
def test_a_harness_with_no_registry_field_reads_no_session(tmp_path, harness):
    """No row field, no read: the label falls back to the shared default."""
    _trial(
        tmp_path,
        harness,
        "sessions/run.jsonl",
        [{"type": "assistant", "effort": "high"}],
    )
    assert results.collect_reasoning_efforts(tmp_path) == ()
