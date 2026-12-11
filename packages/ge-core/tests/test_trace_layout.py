"""Unit tests for the trace group upload layout validator against the copied fixture."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import ge_cli_core.trace_layout as trace_layout
from ge_cli_core.trace_layout import (
    MAX_CODEX_META_LINE_BYTES,
    MAX_CODEX_THREAD_ID_BYTES,
    TraceLayoutError,
    validate_trace_group_links,
    validate_trace_group_paths,
)

_FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "trace-group-layout.json"

_SOURCE_BY_FIXTURE_KEY = {
    "claude": "claude-code",
    "codex": "codex",
    "agy": "antigravity",
    "cursor": "cursor",
    "harbor": "harbor",
}


def _fixture_groups() -> list[tuple[str, list[str]]]:
    """Load all canonical trace-group layout cases from the copied plugin fixture."""
    payload = json.loads(_FIXTURE_PATH.read_text(encoding="utf-8"))
    assert payload["version"] == 1
    assert len(payload["plugin_commit"]) == 40
    return [(name, list(files)) for name, files in payload["groups"].items()]


@pytest.mark.parametrize(("name", "files"), _fixture_groups(), ids=lambda v: str(v))
def test_fixture_layouts_are_accepted(name: str, files: list[str]) -> None:
    """Every canonical group in the copied plugin fixture passes path validation."""
    layout = validate_trace_group_paths(files)
    assert layout.source == _SOURCE_BY_FIXTURE_KEY[name]
    assert layout.lane_count == len(files)
    assert layout.lead_path in files
    if name == "agy":
        assert layout.lead_path == files[0]


def test_single_file_leads_for_multi_lane_sources_are_accepted() -> None:
    """A single lead without lanes is valid for Claude, Codex, and Antigravity."""
    fixture = dict(_fixture_groups())
    for key in ("claude", "codex", "agy"):
        layout = validate_trace_group_paths([fixture[key][0]])
        assert layout.source == _SOURCE_BY_FIXTURE_KEY[key]
        assert layout.lane_count == 1
        assert layout.lane_paths == ()
    dotfile_claude = validate_trace_group_paths([".session.jsonl"])
    assert dotfile_claude.source == "claude-code"
    sessions_claude = validate_trace_group_paths(
        ["sessions.jsonl", "sessions/subagents/agent.jsonl"]
    )
    assert sessions_claude.source == "claude-code"
    assert sessions_claude.lead_path == "sessions.jsonl"
    assert sessions_claude.lane_paths == ("sessions/subagents/agent.jsonl",)
    brain_claude = validate_trace_group_paths(
        ["brain.jsonl", "brain/subagents/agent.jsonl"]
    )
    assert brain_claude.source == "claude-code"
    assert brain_claude.lead_path == "brain.jsonl"
    assert brain_claude.lane_paths == ("brain/subagents/agent.jsonl",)


@pytest.mark.parametrize(
    ("paths", "expected_fragment"),
    [
        ([], "at least one file"),
        (["task.toml"], "unsupported trace group layout"),
        ([".jsonl"], "unsupported trace group layout"),
        (["../escape.jsonl"], "clean relative path"),
        (["/abs/path.jsonl"], "clean relative path"),
        (["lead/subagents/a.jsonl"], "exactly one lead"),
        (["lead.jsonl", "other/subagents/a.jsonl"], "matching lead"),
        (["lead.jsonl", "lead/subagents/nested/a.jsonl"], "subagents"),
        (["a.jsonl", "b.jsonl"], "exactly one lead"),
        (["lead.jsonl", "unrelated.txt"], "unexpected root file"),
        (["sessions/2026/12/bad/rollout.jsonl"], "Codex"),
        (["sessions/2026/12/04/rollout.txt"], "Codex"),
        (["brain/lead-0001/transcript_full.jsonl"], "Antigravity"),
        (
            [
                "brain/lead-0001/.system_generated/logs/transcript_full.jsonl",
                "brain/lead-0001/.system_generated/logs/transcript.jsonl",
            ],
            "twice",
        ),
        (["projects/work/agent-transcripts/c1/c2.jsonl"], "Cursor"),
        (
            [
                "projects/work/agent-transcripts/c1/c1.jsonl",
                "projects/work/agent-transcripts/c2/c2.jsonl",
            ],
            "Cursor",
        ),
        (["trajectory.json"], "Harbor"),
        (["trial/trajectory.json", "other/trajectory.json"], "Harbor"),
        (["trial/trajectory.json", "lead.jsonl"], "mixes files from multiple harness"),
        (
            ["sessions.jsonl", "sessions/2026/12/04/rollout-a.jsonl"],
            "mixes files from multiple harness",
        ),
        (
            ["brain.jsonl", "brain/c1/.system_generated/logs/transcript_full.jsonl"],
            "mixes files from multiple harness",
        ),
    ],
)
def test_invalid_layouts_are_refused_with_specific_reason(
    paths: list[str], expected_fragment: str
) -> None:
    """Unsupported or mismatched paths fail with a message naming the broken rule."""
    with pytest.raises(TraceLayoutError, match=expected_fragment):
        validate_trace_group_paths(paths)


def test_codex_group_requires_parent_thread_id_chain_to_lead() -> None:
    """Every child Codex rollout must chain via `parent_thread_id` back to the lead."""
    paths = [
        "sessions/2026/12/04/rollout-lead.jsonl",
        "sessions/2026/12/04/rollout-child.jsonl",
        "sessions/2026/12/04/rollout-grandchild.jsonl",
    ]
    layout = validate_trace_group_paths(paths)
    # Include >100 leading blank lines to verify no arbitrary line-count cap exists.
    contents = {
        paths[0]: ["\n"] * 120
        + [json.dumps({"type": "session_meta", "payload": {"id": "t-lead"}})],
        paths[1]: [
            json.dumps(
                {
                    "type": "session_meta",
                    "payload": {"id": "t-child", "parent_thread_id": "t-lead"},
                }
            )
        ],
        paths[2]: [
            json.dumps(
                {
                    "type": "session_meta",
                    "payload": {
                        "id": "t-grand",
                        "source": {
                            "subagent": {
                                "thread_spawn": {"parent_thread_id": "t-child"}
                            }
                        },
                    },
                }
            )
        ],
    }
    linked = validate_trace_group_links(layout, contents.__getitem__)
    assert linked.lead_path == paths[0]
    assert linked.lane_count == 3

    orphan_contents = dict(contents)
    orphan_contents[paths[2]] = [
        json.dumps(
            {
                "type": "session_meta",
                "payload": {"id": "t-orphan", "parent_thread_id": "t-unknown"},
            }
        )
    ]
    with pytest.raises(TraceLayoutError, match="parent_thread_id"):
        validate_trace_group_links(layout, orphan_contents.__getitem__)

    duplicate_contents = dict(contents)
    duplicate_contents[paths[2]] = [
        json.dumps(
            {
                "type": "session_meta",
                "payload": {"id": "t-child", "parent_thread_id": "t-lead"},
            }
        )
    ]
    with pytest.raises(TraceLayoutError, match="duplicate thread id"):
        validate_trace_group_links(layout, duplicate_contents.__getitem__)

    cyclic_contents = {
        paths[0]: [json.dumps({"type": "session_meta", "payload": {"id": "t-lead"}})],
        paths[1]: [
            json.dumps(
                {
                    "type": "session_meta",
                    "payload": {"id": "t-a", "parent_thread_id": "t-b"},
                }
            )
        ],
        paths[2]: [
            json.dumps(
                {
                    "type": "session_meta",
                    "payload": {"id": "t-b", "parent_thread_id": "t-a"},
                }
            )
        ],
    }
    with pytest.raises(TraceLayoutError, match="cyclic parent_thread_id"):
        validate_trace_group_links(layout, cyclic_contents.__getitem__)


def test_codex_group_refuses_oversized_metadata_line() -> None:
    """A Codex rollout line exceeding `MAX_CODEX_META_LINE_BYTES` is refused."""
    paths = [
        "sessions/2026/12/04/rollout-lead.jsonl",
        "sessions/2026/12/04/rollout-child.jsonl",
    ]
    layout = validate_trace_group_paths(paths)
    oversized = "x" * (MAX_CODEX_META_LINE_BYTES + 1)
    contents = {
        paths[0]: [oversized],
        paths[1]: [
            json.dumps(
                {
                    "type": "session_meta",
                    "payload": {"id": "t-child", "parent_thread_id": "t-lead"},
                }
            )
        ],
    }
    with pytest.raises(TraceLayoutError, match="limit"):
        validate_trace_group_links(layout, contents.__getitem__)


def test_codex_group_rejects_deep_json_nesting_and_malformed_spawn_parent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Excess JSON depth and non-string spawn parents raise `TraceLayoutError`."""
    paths = [
        "sessions/2026/12/04/rollout-lead.jsonl",
        "sessions/2026/12/04/rollout-child.jsonl",
    ]
    layout = validate_trace_group_paths(paths)
    child_ok = json.dumps(
        {
            "type": "session_meta",
            "payload": {"id": "t-child", "parent_thread_id": "t-lead"},
        }
    )

    def _raise_recursion(_raw: str) -> object:
        """Simulate a JSON decoder depth failure regardless of Python version."""
        raise RecursionError("maximum recursion depth exceeded")

    with monkeypatch.context() as mp:
        mp.setattr(json, "loads", _raise_recursion)
        with pytest.raises(TraceLayoutError, match="nesting limit"):
            validate_trace_group_links(
                layout, {paths[0]: ["[]"], paths[1]: [child_ok]}.__getitem__
            )

    malformed_spawn = json.dumps(
        {
            "type": "session_meta",
            "payload": {
                "id": "t-lead",
                "source": {"subagent": {"thread_spawn": {"parent_thread_id": 123}}},
            },
        }
    )
    with pytest.raises(TraceLayoutError, match="invalid parent_thread_id"):
        validate_trace_group_links(
            layout, {paths[0]: [malformed_spawn], paths[1]: [child_ok]}.__getitem__
        )


def test_codex_group_bounds_thread_id_and_aggregate_metadata_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Oversized per-ID and aggregate retained Codex IDs fail with TraceLayoutError."""
    paths = [
        "sessions/2026/12/04/rollout-lead.jsonl",
        "sessions/2026/12/04/rollout-child.jsonl",
    ]
    layout = validate_trace_group_paths(paths)
    big_id = "t" * (MAX_CODEX_THREAD_ID_BYTES + 1)
    with pytest.raises(TraceLayoutError, match="identifier exceeds size limit"):
        validate_trace_group_links(
            layout,
            {
                paths[0]: [
                    json.dumps({"type": "session_meta", "payload": {"id": big_id}})
                ],
                paths[1]: [
                    json.dumps(
                        {
                            "type": "session_meta",
                            "payload": {"id": "t-child", "parent_thread_id": big_id},
                        }
                    )
                ],
            }.__getitem__,
        )

    with monkeypatch.context() as mp:
        mp.setattr(trace_layout, "MAX_CODEX_META_TOTAL_BYTES", 20)
        with pytest.raises(TraceLayoutError, match="aggregate identifier size limit"):
            validate_trace_group_links(
                layout,
                {
                    paths[0]: [
                        json.dumps(
                            {
                                "type": "session_meta",
                                "payload": {"id": "lead-thread-12345"},
                            }
                        )
                    ],
                    paths[1]: [
                        json.dumps(
                            {
                                "type": "session_meta",
                                "payload": {
                                    "id": "child-thread-12345",
                                    "parent_thread_id": "lead-thread-12345",
                                },
                            }
                        )
                    ],
                }.__getitem__,
            )


def test_codex_group_rejects_lone_surrogate_thread_ids() -> None:
    """JSON-escaped lone surrogates in Codex IDs raise `TraceLayoutError`, not 500."""
    paths = [
        "sessions/2026/12/04/rollout-lead.jsonl",
        "sessions/2026/12/04/rollout-child.jsonl",
    ]
    layout = validate_trace_group_paths(paths)
    bad_lead = '{"type":"session_meta","payload":{"id":"\\ud800"}}'
    good_lead = '{"type":"session_meta","payload":{"id":"t-lead"}}'
    bad_child = (
        '{"type":"session_meta","payload":'
        '{"id":"t-child","parent_thread_id":"\\udc00"}}'
    )
    with pytest.raises(TraceLayoutError, match="UTF-8"):
        validate_trace_group_links(
            layout, {paths[0]: [bad_lead], paths[1]: [bad_child]}.__getitem__
        )
    with pytest.raises(TraceLayoutError, match="UTF-8"):
        validate_trace_group_links(
            layout, {paths[0]: [good_lead], paths[1]: [bad_child]}.__getitem__
        )


def test_trace_group_layout_derives_lane_count_from_paths() -> None:
    """`TraceGroupLayout.lane_count` is derived from `lead_path` and `lane_paths`."""
    from dataclasses import fields

    from ge_cli_core.trace_layout import TraceGroupLayout

    assert "lane_count" not in {field.name for field in fields(TraceGroupLayout)}
    layout = TraceGroupLayout(
        source="claude-code",
        lead_path="lead.jsonl",
        lane_paths=("lead/subagents/a.jsonl", "lead/subagents/b.jsonl"),
        default_label="lead",
    )
    assert layout.lane_count == 3
