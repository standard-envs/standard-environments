"""Scoped native trace discovery uses synthetic trees only."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from ge_cli._trace_discovery import _canonical, _validate, discover_groups
from ge_cli_core.trace_layout import TraceLayoutError


def write(root: Path, name: str, payload: dict | None = None) -> Path:
    """Write a synthetic trace at a native relative path."""
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload or {}) + "\n")
    return path


def rollout(root: Path, name: str, thread: str, parent: str | None = None) -> Path:
    """Write native Codex metadata with the nested spawn parent shape."""
    payload: dict = {"id": thread}
    if parent:
        payload["source"] = {"subagent": {"thread_spawn": {"parent_thread_id": parent}}}
    return write(
        root,
        f"sessions/2026/12/05/{name}.jsonl",
        {"type": "session_meta", "payload": payload},
    )


def test_claude_lane_finds_lead_and_deduplicates(tmp_path: Path) -> None:
    """Selecting a lane finds all siblings and the same group uploads once."""
    lead = write(tmp_path, "lead.jsonl")
    lane = write(tmp_path, "lead/subagents/b.jsonl")
    other = write(tmp_path, "lead/subagents/a.jsonl")
    write(tmp_path, "unrelated.jsonl")
    assert discover_groups([lane, lead, lane]) == [
        {
            "lead.jsonl": lead,
            "lead/subagents/a.jsonl": other,
            "lead/subagents/b.jsonl": lane,
        }
    ]


def test_codex_lane_discovers_only_connected_tree(tmp_path: Path) -> None:
    """A lane resolves its lead, siblings and descendants across rollout order."""
    lead = rollout(tmp_path, "z-lead", "root")
    lane = rollout(tmp_path, "a-lane", "child", "root")
    grandchild = rollout(tmp_path, "b-grandchild", "grand", "child")
    rollout(tmp_path, "unrelated", "unrelated")
    found = discover_groups([lane])[0]
    assert list(found.values()) == [lead, lane, grandchild]
    assert list(found) == [
        str(p.relative_to(tmp_path)) for p in [lead, lane, grandchild]
    ]


def test_explicit_antigravity_order_and_multiple_groups(tmp_path: Path) -> None:
    """Explicit Antigravity conversation order survives separate harness groups."""
    lane = write(tmp_path, "brain/z/.system_generated/logs/transcript_full.jsonl")
    lead = write(tmp_path, "brain/a/.system_generated/logs/transcript.jsonl")
    harbor = write(tmp_path, "trial/trajectory.json", ATIF)
    cursor = write(tmp_path, "projects/demo/agent-transcripts/id/id.jsonl")
    groups = discover_groups([lane, lead, harbor, cursor])
    assert list(groups[0].values()) == [lane, lead]
    assert list(groups[1].values()) == [harbor]
    assert list(groups[2].values()) == [cursor]


ATIF = {
    "schema_version": "ATIF-v1.7",
    "session_id": "sess-1",
    "agent": {"name": "codex", "version": "0.147.0", "model_name": "gpt-5.4-mini"},
    "steps": [],
}


def test_a_harbor_trial_agent_directory_maps_to_the_trial(tmp_path: Path) -> None:
    """Harbor's <trial>/agent/trajectory.json names the trial, not `agent`."""
    trajectory = write(tmp_path, "trial/agent/trajectory.json", ATIF)
    groups = discover_groups([trajectory])
    assert list(groups[0]) == ["trial/trajectory.json"]
    assert list(groups[0].values()) == [trajectory]


def test_a_harbor_step_trajectory_is_named_for_its_trial(tmp_path: Path) -> None:
    """A step's agent/trajectory.json is grouped under the trial, not the step."""
    trajectory = write(tmp_path, "trial/steps/solve/agent/trajectory.json", ATIF)
    groups = discover_groups([trajectory])
    assert list(groups[0]) == ["trial/trajectory.json"]
    assert list(groups[0].values()) == [trajectory]


def test_a_root_agent_directory_is_read_as_the_trial() -> None:
    """A bare /agent/trajectory.json names the trial `agent`, not the root."""
    assert _canonical(Path("/agent/trajectory.json")) == (
        "agent/trajectory.json",
        "harbor",
    )


def test_a_bare_harbor_trajectory_keeps_its_trial_label(tmp_path: Path) -> None:
    """A bare <trial>/trajectory.json still names the trial it is written in."""
    trajectory = write(tmp_path, "trial/trajectory.json", ATIF)
    groups = discover_groups([trajectory])
    assert list(groups[0]) == ["trial/trajectory.json"]
    assert list(groups[0].values()) == [trajectory]


@pytest.mark.parametrize("kind", ["claude", "harbor", "cursor", "antigravity", "codex"])
def test_single_group_directory(tmp_path: Path, kind: str) -> None:
    """A directory containing exactly one native group is deterministic."""
    names = {
        "claude": "lead.jsonl",
        "harbor": "trial/trajectory.json",
        "cursor": "projects/demo/agent-transcripts/id/id.jsonl",
        "antigravity": "brain/id/.system_generated/logs/transcript.jsonl",
    }
    payload = ATIF if kind == "harbor" else None
    path = (
        rollout(tmp_path, "lead", "root")
        if kind == "codex"
        else write(tmp_path, names[kind], payload)
    )
    assert list(discover_groups([path.parent])[0].values()) == [path]


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "unexpected",
        "symlink",
        "ancestor_symlink",
        "traversal",
        "ambiguous",
        "disconnected",
        "cycle",
        "duplicate_id",
        "malformed_codex",
        "unreadable",
    ],
)
def test_refuses_unsafe_or_ambiguous_inputs(
    tmp_path: Path, monkeypatch, case: str
) -> None:
    """Unsafe paths and ambiguous trees fail before producing upload groups."""
    lead = write(tmp_path, "lead.jsonl")
    inputs = [lead]
    if case == "missing":
        inputs = [tmp_path / "missing.jsonl"]
    elif case == "unexpected":
        write(tmp_path, "notes.txt")
        inputs = [tmp_path]
    elif case in {"symlink", "ancestor_symlink"}:
        link = tmp_path / "link"
        link.symlink_to(
            lead if case == "symlink" else tmp_path,
            target_is_directory=case == "ancestor_symlink",
        )
        inputs = [link if case == "symlink" else link / lead.name]
    elif case == "traversal":
        inputs = [tmp_path / "other" / ".." / "lead.jsonl"]
    elif case == "ambiguous":
        write(tmp_path, "other.jsonl")
        inputs = [tmp_path]
    elif case == "unreadable":
        monkeypatch.setattr(
            Path, "open", lambda *a, **k: (_ for _ in ()).throw(PermissionError())
        )
    else:
        inputs = [
            rollout(
                tmp_path,
                "one",
                "one",
                "missing"
                if case == "disconnected"
                else "two"
                if case == "cycle"
                else None,
            )
        ]
        if case in {"cycle", "duplicate_id"}:
            rollout(tmp_path, "two", "two" if case == "cycle" else "one", "one")
        if case == "malformed_codex":
            inputs[0].write_text(
                '{"type":"session_meta","payload":{"id":"one","parent_thread_id":7}}\n'
            )
    with pytest.raises((TraceLayoutError, ValueError), match=".+"):
        discover_groups(inputs)


def test_claude_lane_directory_finds_lead(tmp_path: Path) -> None:
    """An explicitly scoped lane directory resolves its sibling lead file."""
    lead = write(tmp_path, "lead.jsonl")
    lane = write(tmp_path, "lead/subagents/a.jsonl")
    assert list(discover_groups([lane.parent])[0].values()) == [lead, lane]


@pytest.mark.parametrize(
    "name",
    [
        "sessions/not-a-date/wrong.jsonl",
        "brain/id/wrong.jsonl",
        "projects/demo/agent-transcripts/id/wrong.jsonl",
    ],
)
def test_malformed_native_path_is_not_claude(tmp_path: Path, name: str) -> None:
    """A malformed native path cannot silently become a standalone Claude group."""
    path = write(tmp_path, name)
    with pytest.raises(TraceLayoutError):
        discover_groups([path])


def test_explicit_claude_lead_ignores_tool_output(tmp_path: Path) -> None:
    """Lead expansion reads lane transcripts without collecting other artifacts."""
    lead = write(tmp_path, "lead.jsonl")
    lane = write(tmp_path, "lead/subagents/a.jsonl")
    write(tmp_path, "lead/tool-results/result.txt")
    write(tmp_path, "lead/subagents/a.meta.json")
    assert list(discover_groups([lead])[0].values()) == [lead, lane]


def test_validation_refuses_nonregular_lane_before_open() -> None:
    """A special file cannot block discovery on an attempted read."""
    lane = Mock(spec=Path)
    lane.is_file.return_value = False
    lane.open.side_effect = AssertionError("nonregular lane opened")
    with pytest.raises(TraceLayoutError, match="regular file"):
        _validate({"lead.jsonl": lane})
    lane.open.assert_not_called()


def test_native_claude_projects_path_is_supported(tmp_path: Path) -> None:
    """A normal Claude project path is not a malformed Cursor path."""
    lead = write(tmp_path, ".claude/projects/demo/lead.jsonl")
    assert list(discover_groups([lead])[0].values()) == [lead]


@pytest.mark.parametrize("scope", ["project", "session", "lanes"])
def test_claude_directory_ignores_recognized_sidecars(
    tmp_path: Path, scope: str
) -> None:
    """A native session directory expands its group but not tool or metadata files."""
    project = tmp_path / ".claude/projects/demo"
    lead = write(project, "lead.jsonl")
    lane = write(project, "lead/subagents/a.jsonl")
    write(project, "lead/tool-results/result.txt")
    write(project, "lead/subagents/a.meta.json")
    root = {"project": project, "session": project / "lead", "lanes": lane.parent}[
        scope
    ]
    assert list(discover_groups([root])[0].values()) == [lead, lane]


@pytest.mark.parametrize(
    "kind", ["sidecar", "empty", "invalid", "duplicate", "surrogate"]
)
def test_codex_ignores_unrelated_unusable_rollouts(tmp_path: Path, kind: str) -> None:
    """Unrelated files or malformed sessions cannot block a valid selected tree."""
    lead = rollout(tmp_path, "lead", "root")
    lane = rollout(tmp_path, "lane", "child", "root")
    if kind == "sidecar":
        write(tmp_path, "sessions/2026/12/05/notes.json")
    elif kind == "empty":
        (lead.parent / "empty.jsonl").touch()
    elif kind == "invalid":
        write(
            tmp_path,
            "sessions/2026/12/05/invalid.jsonl",
            {"type": "session_meta", "payload": {"id": "other", "parent_thread_id": 7}},
        )
    elif kind == "surrogate":
        rollout(tmp_path, "unrelated", "\ud800")
    else:
        rollout(tmp_path, "unrelated1", "duplicate")
        rollout(tmp_path, "unrelated2", "duplicate")
    assert list(discover_groups([lead])[0].values()) == [lead, lane]


def test_codex_refuses_identifiable_malformed_child(tmp_path: Path) -> None:
    """A malformed lane with a known parent cannot be dropped silently."""
    lead = rollout(tmp_path, "lead", "root")
    write(
        tmp_path,
        "sessions/2026/12/05/lane.jsonl",
        {"type": "session_meta", "payload": {"parent_thread_id": "root"}},
    )
    with pytest.raises(TraceLayoutError):
        discover_groups([lead])


def test_codex_refuses_duplicate_connected_id(tmp_path: Path) -> None:
    """Duplicate IDs in the selected graph cannot choose an arbitrary child."""
    lead = rollout(tmp_path, "lead", "root")
    rollout(tmp_path, "a", "child", "root")
    rollout(tmp_path, "b", "child", "root")
    with pytest.raises(TraceLayoutError):
        discover_groups([lead])


def test_codex_explicit_rollout_ignores_unrelated_symlinks(tmp_path: Path) -> None:
    """Automatic discovery does not read or reject an unrelated symlink."""
    lead = rollout(tmp_path, "lead", "root")
    unrelated = write(tmp_path, "outside.jsonl")
    (lead.parent / "alias.jsonl").symlink_to(unrelated)
    (lead.parent / "alias-dir").symlink_to(tmp_path, target_is_directory=True)
    assert list(discover_groups([lead])[0].values()) == [lead]
    with pytest.raises(TraceLayoutError, match="symlinks"):
        discover_groups([lead.parent / "alias.jsonl"])


def test_codex_metadata_less_selected_rollout_is_standalone(tmp_path: Path) -> None:
    """The converter accepts a lone rollout without session metadata."""
    lead = write(tmp_path, "sessions/2026/12/05/lead.jsonl", {"type": "event_msg"})
    assert list(discover_groups([lead])[0].values()) == [lead]


def test_codex_metadata_less_lead_cannot_drop_identified_child(tmp_path: Path) -> None:
    """A known child linked to the fallback stem still needs valid lead metadata."""
    lead = write(tmp_path, "sessions/2026/12/05/lead.jsonl", {"type": "event_msg"})
    rollout(tmp_path, "lane", "child", "lead")
    with pytest.raises(TraceLayoutError):
        discover_groups([lead])
