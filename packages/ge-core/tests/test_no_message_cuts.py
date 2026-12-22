"""Repo guard: no view or projector may cut or replace an agent message."""

from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]

#: Where an agent message is read, projected, served or drawn.
SURFACES = (
    "web/src/data/hooks.ts",
    "web/src/data/trial-stream.ts",
    "web/src/modules/transcript-viewer/module.tsx",
    "web/src/app/(app)/trials/[id]/trial-review.tsx",
    "services/api/src/ge_api/services/trial_artifacts.py",
    "services/api/src/ge_api/routers/trials.py",
    "packages/ge-cli-core/src/ge_cli_core/codex_projection.py",
    "packages/ge-cli-core/src/ge_cli_core/codex_exec_projection.py",
    "packages/ge-cli-core/src/ge_cli_core/claude_code_projection.py",
    "packages/ge-cli-core/src/ge_cli_core/goose_projection.py",
    "packages/ge-cli-core/src/ge_cli_core/grok_build_projection.py",
    "packages/ge-cli-core/src/ge_cli_core/universal_projection.py",
    "packages/ge-cli-core/src/ge_cli_core/live_models.py",
    "packages/ge-core/src/ge_core/live/native_tail.py",
    "packages/ge-core/src/ge_core/live/publisher.py",
    "packages/ge-core/src/ge_core/live_trajectory.py",
    "packages/ge-core/src/ge_core/live_relay.py",
)

#: Text a cut message used to be replaced with, and the helper that wrote it.
FORBIDDEN = (
    "omitted from preview",
    "omitted from live preview",
    "not shown;",
    "not shown\\n",
    "omitted_note",
    "tail only",
    "Trajectory truncated",
    "instruction truncated",
    "Tool result tail omitted",
    "download raw agent output",
)


@pytest.mark.parametrize("surface", SURFACES)
def test_a_surface_writes_no_replacement_for_a_message(surface: str) -> None:
    """The surface contains none of the placeholder strings or their helper."""
    source = (ROOT / surface).read_text()
    found = [text for text in FORBIDDEN if text in source]
    assert not found, f"{surface} writes {found}"
